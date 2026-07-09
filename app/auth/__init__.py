"""OAuth Authorization Server 겸임 계층 (γ, ADR-026).

우리 MCP 서버가 OAuth AS를 겸임하고 카카오는 upstream identity provider로만 위임한다.
이 패키지는 그 인가 primitives를 담는다: `tokens`(MCP access token JWT 발급·검증),
`crypto`(카카오 토큰 at-rest 암호화). state·auth code 등 인가 단기 상태와 카카오 토큰
저장은 `app.store`(UserStore)가 맡는다. 외부 엔드포인트 배선은 이후 subphase(C1-3/4).
"""
