# 住宅分时电价套餐推荐变更回执

`sample_data/request.json` 是完整查询实例。`sample_data/field_catalog.json` 包含初始目录和演练变更。选择任一已记录的行更正，会在后续回执里看到该行的新版本。

运维需要对比 `meter_offer` 数据时，先查看 `release`、`live_release` 和记录的 `row_version`，再检查观察证据的 `rules_revision`。目录回滚可以恢复正常旧索引，永久撤回保持生效。

试发对照单（`/api/exposures`）的放行回执给出 `release_scope`（本次实际放行档位）与 `held`（因窗口过期或样本冲突留下次的档位及原因）。放行产生的新版本同样带有 `row_version`，在后续推荐回执里可直接对账；待放行对照单的档位以 `trial-tier-withheld` 原因从推荐中屏蔽。
