# 트라이팟 아침 판정

매일 아침 나스닥100 종가로 트라이팟 1.0과 2.0 단계를 계산해 텔레그램으로 보내고 대시보드를 갱신한다. GitHub Actions가 혼자 실행한다.

- 실행 시각: 한국 06:41. 빠지거나 실패한 날은 07:23에 한 번 더. GitHub이 붐비면 늦을 수 있다.
- 바로 돌리기: Actions > 매일 아침 판정 > Run workflow
- 비밀 값: Settings > Secrets and variables > Actions 의 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`. 코드에 적지 않는다.
- 규칙과 비중: `tripod.py`, 화면: `page.html`, 지난 판정: `history.csv`

규칙 설명을 계산한 값이며 매매 권유가 아니다.
