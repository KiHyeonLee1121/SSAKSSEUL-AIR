<p align="center">
  <img src="docs/assets/ssaksseul-air-logo.jpg" alt="SSAKSSEUL AIR" width="560">
</p>

# WE-MEET AI 드론 대시보드

Jetson에서 오염물 세그멘테이션과 영상 확인을 수행하는 대시보드입니다. **영상촬영** 모드에서도 기존 카메라 영상과 탐지 오버레이를 볼 수 있습니다. 모드를 전환하면 진행 중인 Dry Run 임무가 해제되고 서버가 새 임무 요청을 차단합니다. AI 탐지 스위치는 운용 모드와 별도로 동작합니다.

**Dry Run**은 노즐 기준점으로 정렬 오차를 계산하는 모의 운용입니다. 이 대시보드의 비행 컨트롤러 연결은 텔레메트리 수신 전용이며, Live 제어와 실제 분사는 차단됩니다.

## Jetson에서 실행

기존에는 Jetson Linux R36.5.0과 Python 3.10 환경에서 검증했습니다. 로컬 런처는 `~/.venvs/we-meet-inference/bin/jetson-python`을 사용합니다. [런타임 래퍼와 systemd 유닛](deployment/)을 참고하고, systemd의 실행 경로를 실제 체크아웃 위치에 맞춥니다.

```sh
./run-dashboard
./run-dashboard --source /path/to/fixture.mp4 --port 8766
./run-inference /path/to/image.jpg /path/to/output
```

Jetson 브라우저에서 `http://127.0.0.1:8765/`를 엽니다. 노트북에서는 아래 명령으로 포트를 전달한 뒤 같은 주소를 엽니다. `JETSON_USER`와 `JETSON_IP`는 해당 환경의 값으로 바꿉니다.

```sh
ssh -N -L 8765:127.0.0.1:8765 JETSON_USER@JETSON_IP
```

수동 장착한 1노즐형 또는 4노즐형을 선택하고 오프셋과 간격을 미리 봅니다. **적용**은 현재 Dry Run 기준을 바꾸고 **저장**은 다음 시작에서 보정값을 복원할 수 있게 합니다. 장착 확인과 임무 승인은 새 세션에서 초기화됩니다.

## 검증과 작업 자료

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=dashboard \
  "$HOME/.venvs/we-meet-inference/bin/jetson-python" -m unittest discover -s dashboard/tests -v
./run-dashboard --compare
./run-dashboard --profile-store verification/fixtures/quad-profile.example.json \
  --replay-observations verification/fixtures/synthetic-observations.jsonl
```

- [운영·검증 및 롤백 기록](dashboard/운영%20및%20검증.txt)
- [이전 설계와 후속 구현안](docs/)
- [브라우저·성능 검증 도구 및 모의 관측](verification/)
- [학습 설정·실험 결과 및 체크포인트 백업](training/)

이 저장소의 첫 가져오기 커밋은 2026-11-26 Jetson 로컬 대시보드 백업으로 복원했습니다. 후속 통합은 다음 커밋에서 확인할 수 있습니다.
