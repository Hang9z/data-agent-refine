"""Doris 查询密码的加密与解密。"""

from cryptography.fernet import Fernet, InvalidToken

from app.identity.errors import DorisCredentialError


class DorisCredentialCipher:
    """使用 Fernet 加密与解密 Doris 查询密码。"""

    def __init__(self, encryption_key: str) -> None:
        """使用 Fernet 密钥初始化凭据加密器。"""
        self._fernet = Fernet(encryption_key.encode("ascii"))

    def encrypt(self, password: str) -> str:
        """加密 Doris 查询密码。"""
        if not password:
            raise ValueError("密码不能为空")
        return self._fernet.encrypt(password.encode("utf-8")).decode("ascii")

    def decrypt(self, encrypted_password: str) -> str:
        """解密 Doris 查询密码。"""
        if not encrypted_password:
            raise DorisCredentialError("加密密码不能为空")

        try:
            password = self._fernet.decrypt(
                encrypted_password.encode("ascii")
            ).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise DorisCredentialError("Doris 查询密码解密失败") from exc
        if not password:
            raise DorisCredentialError("解密后的密码为空")
        return password