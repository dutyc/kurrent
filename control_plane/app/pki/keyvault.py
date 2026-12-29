"""CA 私钥静态加密：AES-256-GCM 信封 + 状态根之外的主密钥。

密文格式：
  HEXCHORA-CA-KEY-V1
  base64url(nonce[12] || ciphertext)

AAD = "hexchora-ca-key:v1|<kind>/<root_id>"（boot CA 使用 "boot"）。
主密钥必须是恰好 32 字节，由部署方放在状态根之外（HEXCHORA_CP_CA_MASTER_KEY_FILE）。
缺失、长度错误或解密失败均抛 KeyVaultError，不回退明文。
"""

import base64
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..core.config import settings

MAGIC = b"HEXCHORA-CA-KEY-V1\n"
MASTER_KEY_BYTES = 32
_NONCE_BYTES = 12


class KeyVaultError(RuntimeError):
    pass


def master_key() -> bytes:
    path = Path(settings.ca_master_key_file)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise KeyVaultError(f"CA master key is unreadable: {path}: {exc}") from exc
    if len(data) != MASTER_KEY_BYTES:
        raise KeyVaultError(
            f"CA master key must be exactly {MASTER_KEY_BYTES} bytes: {path} (got {len(data)})")
    return data


def validate_master_key() -> Path:
    """启动期预检主密钥；失败即抛错（由启动路径记录退化状态）。"""
    path = Path(settings.ca_master_key_file)
    master_key()
    return path


def _aad(context: str) -> bytes:
    return f"hexchora-ca-key:v1|{context}".encode()


def encrypt_private_key(pem: bytes, *, context: str) -> bytes:
    key = master_key()
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, pem, _aad(context))
    return MAGIC + base64.urlsafe_b64encode(nonce + ciphertext) + b"\n"


def decrypt_private_key(blob: bytes, *, context: str) -> bytes:
    if not blob.startswith(MAGIC):
        if b"PRIVATE KEY" in blob:
            raise KeyVaultError(
                "plaintext CA private key is not accepted; reset the state root and re-run hexchora init")
        raise KeyVaultError("invalid CA private key envelope")
    body = blob[len(MAGIC):].strip()
    try:
        raw = base64.urlsafe_b64decode(body)
    except Exception as exc:
        raise KeyVaultError("invalid CA private key envelope encoding") from exc
    if len(raw) <= _NONCE_BYTES:
        raise KeyVaultError("invalid CA private key envelope length")
    nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
    try:
        return AESGCM(master_key()).decrypt(nonce, ciphertext, _aad(context))
    except InvalidTag as exc:
        raise KeyVaultError(
            f"CA private key authentication failed for {context} (wrong master key or tampered file)") from exc


def write_encrypted_key(path: Path, pem: bytes, *, context: str) -> None:
    from .common import _write_private
    _write_private(Path(path), encrypt_private_key(pem, context=context))
