"""GitHub Actions 게이트 — 장이 열려 있는 동안에는 수집을 건너뛰게 한다.

왜 필요한가
-----------
`update_kr.yml` 은 11:05 UTC(20:05 KST)를 요청하지만 GitHub 은 그 시각에 큐에
넣겠다는 약속만 한다. 이 저장소에서는 몇 시간씩 밀리는 일이 흔하고,
2026-12-07 예약분은 **13시간 반 늦게 2026-12-08 09:20(개장 20분 뒤)** 에 돌았다.
그 바람에 코스피 5243.62 / 코스닥 699.56 이라는 장중 값이 12/08 종가로 박혔다.
진짜 종가는 5328.41 / 729.53 이었고, 코스닥은 +3.1% 인 날이 -1.1% 로 뒤집혀
보였다.

수집기 쪽은 `krx_alignment.session_in_progress()` 가 막아 두었으므로 이제 장중에
돌아도 틀린 값이 들어가지는 않는다. 다만 그대로 두면 워크플로가 아무것도 못
하면서 실패로 끝나 매일 빨간 X 가 쌓인다. 이 게이트는 그런 날 **깨끗하게 건너뛰게**
해서, 저녁 20:05 로컬 예약 작업이 제 몫을 하도록 비켜 준다.

쓰는 법 (워크플로 안에서)
    - id: gate
      run: python scripts/session_gate.py
    - if: steps.gate.outputs.skip != 'true'
      run: python scripts/fetch_prices.py
"""
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import krx_alignment as ka  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def main():
    live = ka.session_in_progress()
    skip = "true" if live else "false"
    if live:
        print(f"{live} 장이 아직 끝나지 않았습니다 — 이번 실행은 건너뜁니다. "
              f"종가 확정은 {ka.close_send_time()} 이후이고, "
              f"저녁 20:05 로컬 예약 작업이 받아 갑니다.")
    else:
        print("장 마감 상태 — 수집을 진행합니다.")

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"skip={skip}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
