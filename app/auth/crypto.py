"""카카오 토큰 at-rest 암호화 — UserStore 저장 경계(ADR-026 ⓔ/ⓕ).

kapi(톡캘린더) 호출용 카카오 access/refresh 토큰은 저장이 필수이므로, DB에 넣기 전
Fernet(대칭 AEAD)로 암호화한다. 키는 배포 시 env 주입(C1은 env — 프로덕션 키 관리는
DEPLOY gate에서 KMS 등으로 확정, ADR-026 ⓕ). 이 경계 밖(엔진·응답)엔 평문만 오간다.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

__all__ = ["InvalidToken", "TokenCipher"]


class TokenCipher:
    """Fernet 기반 문자열 암/복호. 저장 직전 암호화, 조회 직후 복호화한다."""

    def __init__(self, key: str | bytes) -> None:
        # 잘못된 키는 저장 런타임이 아니라 여기서 즉시 실패시킨다(설정 오류 조기 발견).
        self._fernet = Fernet(key if isinstance(key, bytes) else key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        return self._fernet.decrypt(ciphertext.encode()).decode()

    @staticmethod
    def generate_key() -> str:
        """개발·테스트용 새 Fernet 키(urlsafe base64 32바이트) 생성."""
        return Fernet.generate_key().decode()
