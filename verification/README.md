# Jetson 검증 보조 도구

## API 영상 부하 비교

대시보드를 파일 영상과 테스트 포트로 실행한 뒤 HTTP 상태와 오버레이를 650ms마다 조회합니다. 같은 영상과 실행 설정을 사용해 이전 버전과 비교합니다.

```sh
python3 verification/bench.py 8766 1 7
python3 verification/bench.py 8766 3 7
```

매개변수는 각각 대시보드 포트, 동시 클라이언트 수, 실행 초입니다. 원래 시험은 Ultralytics 샘플 이미지를 640×360, 10 FPS 파일로 반복해 수행했습니다.

## Chrome 기능 확인

임시 폴더와 새 프로필 파일을 사용해 Chrome과 대시보드를 실행합니다. 파일 영상은 모델이 마스크를 검출하는 짧은 영상을 사용합니다. Python에서 `websocket-client`를 사용할 수 있어야 합니다.

```sh
scratch=$(mktemp -d)
./run-dashboard --source /path/to/fixture.mp4 --port 8766 \
  --profile-store "$scratch/profile.json" \
  --record-observations "$scratch/observations.jsonl"
```

다른 셸에서 임시 Chrome 프로필을 준비하고 대시보드 페이지를 엽니다.

```sh
chrome_profile=$(mktemp -d)
google-chrome --headless --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9229 --user-data-dir="$chrome_profile" http://127.0.0.1:8766/
```

```sh
python3 verification/browser.py 9229 8766
```

`fixtures/`에는 실제 카메라나 항법 데이터 없이 비교할 수 있는 합성 관측과 4노즐 예시 설정이 있습니다.
