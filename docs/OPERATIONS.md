# 住宅分时电价套餐推荐运行演练

当居民电费咨询专员验证一次变更时，先用命令行运行 `PYTHONPATH=src python3 -m meter_choice demo`，核对初始回执和异常回执的 `release` 与 `state`。正常请求为 `tou`。未来和未知版本的采样被排除，选项可采用目录兜底，回执展示估费区间与误差。

随后启动容器并调用 `/api/tariffs/recommend`。用样例请求确认当前版本和 `tariff_plan`，再用管理员凭据发布 `sample_data/amendment.json`。正常场景返回 `estimate-issued`。样例事故后预期状态为 `estimate-issued`，恢复请求预期为 `estimate-issued`。

完成时，检查正常与事故状态的原因和观测版本都能对账。重新启动同一数据目录，确认服务继续读取最后版本。遇到 409 时先读取 `/healthz`，审查操作的版本与标识再决定重试。

## 试发对照单演练

新电价先建试发对照单，再凭单放行。样例文件是 `sample_data/exposure_docket.json`（建单）和 `sample_data/exposure_release.json`（放行）。

```sh
PYTHONPATH=src python3 -m meter_choice exposure sample_data/exposure_docket.json
PYTHONPATH=src python3 -m meter_choice request sample_data/request.json
PYTHONPATH=src python3 -m meter_choice exposure sample_data/exposure_release.json
PYTHONPATH=src python3 -m meter_choice request sample_data/request.json
```

核对要点：

1. 建单回执的 `evidence` 给出每档 `window_open`、`sample_consistent` 和 `projected_savings`；样本不一致时 `savings_admissible=false`，放行只会得到 `held`，目录不前进。
2. 放行前的推荐回执包含脱落原因 `trial-tier-withheld`，试算档位不在 `items` 中。
3. 放行在同一个新版本原子生效，`release_scope` 是服务裁定的实际放行档位；过期档位移到 `held` 等下次。
4. 放行后的推荐回执里，该档 `row_version` 与顶层 `release` 同步前进，可据此对账实际生效电价。
5. 若建单后先做了常规改价，放行返回 409 `stale-exposure-base`，需按新版本重新建单。HTTP 下 `/api/exposures` 与发布、回滚一样需要 `SERVICE_ADMIN_KEY` 操作员令牌。
