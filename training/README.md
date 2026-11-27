# WE-MEET 학습 결과

| 실험 | 로컬에서 복구한 내용 |
|---|---|
| [yolo11s_seg_640](yolo11s_seg_640/) | 원본 학습 인수 및 epoch별 결과 |
| [hard_832](hard_832/) | 어려운 샘플 추가 실험 인수, epoch별 결과, 마지막 epoch 메타데이터 |

Jetson 실행용 파일은 저장소 루트의 `we-meet cv모델 최종.pt`입니다. SHA-256은 `7a127267c96cc2eb0b3f7b752f3f2c6a60bef19677fea36d3d61b3fc8aa465cb`입니다.

[학습 재개 백업 릴리스](https://github.com/KiHyeonLee1121/we-meet-project-2/releases/tag/jetson-training-backups)의 `we-meet-training-resume.zip`에는 두 실험의 원본 재개 아카이브가 들어 있습니다. 각 아카이브의 `weights`에는 `best.pt`와 `last.pt`가 있습니다. 훈련 데이터 원본은 보관된 아카이브에 없습니다. ZIP SHA-256은 `1bf9012cb9a2634002f8fd5a0c781ac0243f231831098c24137cfa0b736f1744`입니다.
