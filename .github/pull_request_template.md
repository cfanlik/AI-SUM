## 意图 (Intent)
- 变更摘要: 
- 关联 Issue / 决策: 

## 风险与门型
- **门型**: `two-way door` | `one-way door`（评分门禁 / 写库 Schema / `master` 公开仓必选 `one-way door`）
- **改动分类**: `composes` | `extends` | `adds`
- **Cleanup / Revisit if**: `none` | `<待清理项与触发条件>`

## 验证证据 (Testing)
- [ ] `python3 -m compileall` 通过
- [ ] 主回归 8 组 + 独立进程 `test_opus_distribution.py` 通过（`local == CI`）
- [ ] 涉及评分/阈值调整已附 `Diff Audit` 且严守 `flow_coverage >= 0.50` / `s3_blocked=1` 过滤
- [ ] 未触碰 `log/` 目录（防阻塞 `VPS-C` `git pull --ff-only`）
- [ ] **测试断言变更说明**（若同改业务代码与测试断言，必填原因）: 

## Human Checklist（仅列需人工项，无则填 `none`）
- [ ] 
