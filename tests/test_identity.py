"""身份与权限模块离线模拟测试（不依赖外部 PostgreSQL / Doris）。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, dataclass
from typing import Any, cast

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

import main
from app.dependencies import get_web_resources
from app.identity.api.dependencies import CurrentUserDep
from app.identity.api.schemas import UserResponse
from app.identity.errors import (
    DorisCredentialError,
    QueryPrincipalNotConfiguredError,
    UserSelectionRequiredError,
)
from app.identity.models.account import User
from app.identity.models.doris import DorisQueryIdentity
from app.identity.repositories.identity import IdentityPGRepo
from app.identity.services.credential import DorisCredentialCipher
from app.identity.services.identity import IdentityService
from app.shared.errors.exc_handlers import register_exception_handlers


class FakeAsyncSession:
    """模拟 AsyncSession：基于内存数据响应 IdentityPGRepo 的查询。"""

    def __init__(
        self,
        users: list[User],
        identities: list[DorisQueryIdentity],
    ) -> None:
        self._users = users
        self._identities = identities
        self.closed = False

    async def scalars(self, stmt: Any) -> list[Any]:
        entity = stmt.column_descriptions[0]["entity"]
        if entity is User:
            return sorted(self._users, key=lambda u: u.id)
        return []

    async def scalar(self, stmt: Any) -> Any:
        entity = stmt.column_descriptions[0]["entity"]
        params = stmt.compile().params
        if entity is User:
            user_id = next(iter(params.values()))
            return next((u for u in self._users if u.id == user_id), None)
        if entity is DorisQueryIdentity:
            role_name = next(iter(params.values()))
            return next(
                (i for i in self._identities if i.role_name == role_name),
                None,
            )
        return None


class FakePostgresManager:
    """模拟 PostgresClientManager，记录打开过的会话以便断言关闭状态。"""

    def __init__(
        self,
        users: list[User],
        identities: list[DorisQueryIdentity],
    ) -> None:
        self._users = users
        self._identities = identities
        self.sessions: list[FakeAsyncSession] = []

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[FakeAsyncSession]:
        sess = FakeAsyncSession(self._users, self._identities)
        self.sessions.append(sess)
        try:
            yield sess
        finally:
            sess.closed = True


@dataclass(frozen=True, slots=True)
class FakeWebResources:
    """模拟 WebResources，仅提供测试用 auth 管理器。"""

    auth: FakePostgresManager


@dataclass(frozen=True)
class MockEnv:
    key: str
    cipher: DorisCredentialCipher
    passwords: dict[str, str]
    users: list[User]
    identities: list[DorisQueryIdentity]
    resources: FakeWebResources


def _build_mock_env() -> MockEnv:
    key = Fernet.generate_key().decode("ascii")
    cipher = DorisCredentialCipher(key)
    passwords = {
        "dataagent_admin": "admin_secret_123",
        "dataagent_growth": "growth_secret_456",
        "dataagent_supply_chain": "supply_secret_789",
    }
    identities = [
        DorisQueryIdentity(
            role_name="dataagent_admin",
            description="管理员：ecommerce 全部表只读",
            query_user="dataagent_admin_query",
            encrypted_password=cipher.encrypt(passwords["dataagent_admin"]),
            workload_group="normal",
        ),
        DorisQueryIdentity(
            role_name="dataagent_growth",
            description="增长域：16 张业务表只读",
            query_user="dataagent_growth_query",
            encrypted_password=cipher.encrypt(passwords["dataagent_growth"]),
            workload_group="normal",
        ),
        DorisQueryIdentity(
            role_name="dataagent_supply_chain",
            description="供应链域：15 张业务表只读",
            query_user="dataagent_supply_chain_query",
            encrypted_password=cipher.encrypt(passwords["dataagent_supply_chain"]),
            workload_group="normal",
        ),
    ]
    # 故意乱序存入，验证 list_users 的 order_by(User.id)
    users = [
        User(id=3, username="supply_chain", doris_role_name="dataagent_supply_chain"),
        User(id=1, username="admin", doris_role_name="dataagent_admin"),
        User(id=2, username="growth", doris_role_name="dataagent_growth"),
    ]
    resources = FakeWebResources(auth=FakePostgresManager(users, identities))
    return MockEnv(
        key=key,
        cipher=cipher,
        passwords=passwords,
        users=users,
        identities=identities,
        resources=resources,
    )


def test_list_users_endpoint() -> None:
    """实测 main.app 的 GET /api/v1/users 完整链路。"""
    env = _build_mock_env()
    main.app.dependency_overrides[get_web_resources] = lambda: env.resources
    try:
        client = TestClient(main.app)
        resp = client.get("/api/v1/users")
    finally:
        main.app.dependency_overrides.clear()

    assert resp.status_code == 200
    assert resp.json() == [
        {"id": 1, "username": "admin", "doris_role_name": "dataagent_admin"},
        {"id": 2, "username": "growth", "doris_role_name": "dataagent_growth"},
        {
            "id": 3,
            "username": "supply_chain",
            "doris_role_name": "dataagent_supply_chain",
        },
    ]
    assert len(env.resources.auth.sessions) == 1
    assert env.resources.auth.sessions[0].closed is True


def test_current_user_dep_and_error_handlers() -> None:
    """实测 CurrentUserDep 的正常识别、401（缺头/不存在）与 422（非法格式）。"""
    env = _build_mock_env()
    test_app = FastAPI()
    register_exception_handlers(test_app)
    test_app.dependency_overrides[get_web_resources] = lambda: env.resources

    @test_app.get("/_test/me", response_model=UserResponse)
    async def read_me(user: CurrentUserDep) -> UserResponse:
        return UserResponse.model_validate(user)

    client = TestClient(test_app)

    # 1. 合法 X-User-ID
    ok_resp = client.get("/_test/me", headers={"X-User-ID": "2"})
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {
        "id": 2,
        "username": "growth",
        "doris_role_name": "dataagent_growth",
    }

    # 2. 缺少 X-User-ID -> 401 problem+json
    missing_resp = client.get("/_test/me")
    assert missing_resp.status_code == 401
    assert missing_resp.headers["content-type"].startswith("application/problem+json")
    assert missing_resp.json()["type"] == "user-selection-required"

    # 3. 不存在的用户 ID -> 401 problem+json
    unknown_resp = client.get("/_test/me", headers={"X-User-ID": "999"})
    assert unknown_resp.status_code == 401
    assert unknown_resp.headers["content-type"].startswith("application/problem+json")
    assert unknown_resp.json()["type"] == "user-selection-required"
    assert "detail" in unknown_resp.json()

    # 4. 非法格式（0 / 非数字）-> 422 validation-error
    for bad_val in ("0", "-1", "abc"):
        bad_resp = client.get("/_test/me", headers={"X-User-ID": bad_val})
        assert bad_resp.status_code == 422
        assert bad_resp.headers["content-type"].startswith("application/problem+json")
        assert bad_resp.json()["type"] == "validation-error"

    assert all(s.closed for s in env.resources.auth.sessions)


def test_credential_cipher_and_query_principal() -> None:
    """测试加解密、凭据解析及安全约束（不可变、日志不泄露明文密码）。"""
    env = _build_mock_env()

    async def _run() -> None:
        async with env.resources.auth.session() as session:
            service = IdentityService(IdentityPGRepo(cast(AsyncSession, session)))

            principal = await service.get_query_principal(2, env.cipher)
            assert principal.role_name == "dataagent_growth"
            assert principal.query_user == "dataagent_growth_query"
            assert principal.password == env.passwords["dataagent_growth"]
            assert env.passwords["dataagent_growth"] not in repr(principal)

            with pytest.raises(FrozenInstanceError):
                principal.password = "hacked"  # type: ignore[misc]

            with pytest.raises(UserSelectionRequiredError):
                await service.get_query_principal(999, env.cipher)

            wrong_cipher = DorisCredentialCipher(Fernet.generate_key().decode("ascii"))
            with pytest.raises(DorisCredentialError):
                await service.get_query_principal(2, wrong_cipher)

    asyncio.run(_run())


def test_missing_role_identity_raises_500_error() -> None:
    """用户存在但角色未配置查询凭据时，抛出 QueryPrincipalNotConfiguredError。"""
    orphan_user = User(id=4, username="orphan", doris_role_name="missing_role")
    session = FakeAsyncSession(users=[orphan_user], identities=[])
    service = IdentityService(IdentityPGRepo(cast(AsyncSession, session)))
    cipher = DorisCredentialCipher(Fernet.generate_key().decode("ascii"))

    async def _run() -> None:
        with pytest.raises(QueryPrincipalNotConfiguredError):
            await service.get_query_principal(4, cipher)

    asyncio.run(_run())


def test_cipher_rejects_invalid_inputs() -> None:
    """校验加解密对非法密钥、空密码、篡改密文的拦截。"""
    with pytest.raises(ValueError):
        DorisCredentialCipher("invalid-key")

    cipher = DorisCredentialCipher(Fernet.generate_key().decode("ascii"))
    with pytest.raises(ValueError):
        cipher.encrypt("")

    with pytest.raises(DorisCredentialError):
        cipher.decrypt("not-a-valid-fernet-token")
