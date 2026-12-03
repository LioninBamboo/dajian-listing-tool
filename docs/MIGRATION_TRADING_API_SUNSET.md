# Trading API 下线迁移方案

> 起草：2026-12-02 ｜ 硬截止：**2027-06-30**（eBay 不批延期） ｜ 内部目标：**2027-03-31 全部切完**，留 3 个月缓冲

## 0. 结论先行

- **鉴权不用改**：所有 Trading 调用已用 OAuth（`X-EBAY-API-IAF-TOKEN`），Auth'n'Auth 下线与我们无关。
- **Finding / Shopping API 未使用**，不涉及。
- **要迁的是 Trading XML API**：代码约 20 个文件、15 种调用。
- **存量 listing 只有汽配店 AquaRides 需要迁**：主店 1445/1445、GrovePop 492/492 已是 Inventory 管理；AquaRides 202 条里 **200 条是 Trading 刊登**（2026-12-02 只读普查）。
- 本次迁移**不带来定价/选品能力提升**，纯保命工程。Marketplace Insights（成交数据）仍需单独申请。

## 1. 现状盘点

### 1.1 在线 listing 来源（2026-12-02）

| 店铺 | 实例目录 | 在线 | Inventory | Trading |
|---|---|---|---|---|
| 主店 | Dajian_Listing_Tool | 1445 | 1445 | 0 |
| GrovePop | GrovePop_Listing_Tool | 492 | 492 | 0 |
| AquaRides | AutoParts_Listing_Tool | 202 | 2 | **200** |

判定方法：GetMyeBaySelling ActiveList 的 ItemID，对照 Inventory `GET /offer?sku=` 返回的 `listing.listingId`；AquaRides 200 条全部 404（Inventory 中不存在）。

AquaRides 那 200 条的附加特征（按本地 DB 存档估算，非线上实读）：
- **187/200 描述超过 4000 字符**（中位 4674，最长 6733）。Inventory 的 `listingDescription` 实测上限 4000（errorId 25718）→ **迁移前必须先缩描述**。
- 仅 **14/200** 带 fitment（`motorsCompatibility.compatibleProducts`）。
- 类目集中在 63700 / 43994 / 33653 / 179511 / 25621 / 179506 等，含 Motors P&A。
- store_profile：`listing_channel: trading`、`ebay_site_id: 100`；注释记录 Inventory API 不接受 `EBAY_MOTORS_US`（errorId 2004），只能用 `EBAY_US`。**Motors 类目能否经 Inventory 发布/管理是本方案最大未知数**，见 P0。

### 1.2 代码调用点

| 旧调用 | 用途 | 主要位置 | 新接口 |
|---|---|---|---|
| `GetItem` | 读线上状态/标题/描述/fitment/价格 | `ebay_trading_client`、`real_ebay_client`、`active_listing_optimizer/{__init__,daily_optimize}`、`inventory_sync/sync_service`、`ebay_ad_service`、`live_listing_reconcile`、`listing_status_sync`、`motors_trading`、`sold_through_relist`；脚本：`ad_restore_audit`、`batch_smart_bid`、`batch_smart_reprice`、`cro_send_offer`、`fitment_audit`、`order_source_recheck`、`sales_health_check`、`trading_content_qc` | Inventory `getOffer` / `getInventoryItem` / `getProductCompatibility`；买家视角状态用 Browse `getItem`（应用 token） |
| `GetMyeBaySelling` ActiveList | 拉全量在线 listing | `listing_status_sync.fetch_all_active_listings`、`active_listing_optimizer`、`daily_optimize`、`server.py` | Inventory `getInventoryItems` 分页 + `getOffers`；或 Sell Feed `LMS_ACTIVE_INVENTORY_REPORT` |
| `GetMyeBaySelling` SoldList | 近 60 天售出 | `ebay_trading_client.get_sold_listings` | Fulfillment `getOrders` |
| `GetOrders` | 订单 | `scheduler_daemon.py`、`scripts/order_source_recheck.py` | Fulfillment `getOrders` |
| `ReviseFixedPriceItem` / `ReviseItem` | 改价、改标题/描述、补 fitment；Inventory 盲区兜底 | `repricing_guard`、`inventory_sync/sync_service`、`active_listing_optimizer`、`motors_trading`、`batch_smart_reprice`、`fitment_audit`、`reanalyze_and_revise_auto`、`trading_content_qc`、`cro_title_rewrite`、`remove_supplier_brand_from_published_titles` | `createOrReplaceInventoryItem`（标题/aspects）+ `updateOffer`（价格/描述/类目）+ `publishOffer`；fitment 用 `createOrReplaceProductCompatibility` |
| `ReviseInventoryStatus` | 改库存/价格 | `inventory_sync/sync_service` | `bulkUpdatePriceQuantity` |
| `VerifyRelistItem` / `RelistFixedPriceItem` | 重新上架 | `inventory_sync/sync_service`、`sold_through_relist` | Inventory 无 relist：对已有 offer 重新 `publishOffer` |
| `AddFixedPriceItem` / `VerifyAddFixedPriceItem` | 新刊登（Trading 渠道） | `motors_trading`、`store_profile`、`sold_through_relist`、`batch_publish.py` | `createOffer` + `publishOffer` |
| `EndItem` / `EndFixedPriceItem` | 下架 | `ebay_trading_client.end_item`、若干 CRO 一次性脚本 | `withdrawOffer` |
| `UploadSiteHostedPictures` | 传图 | `real_ebay_client`、`ebay_media_images` | Media API（已有实现与测试，只需去掉旧分支） |
| `GetCategories` / `GetCategoryFeatures` | 类目元数据 | 零散 | Taxonomy API + Metadata API |

一次性脚本（`_tmp_*`、`tmp_*`、`scripts/_cro_traffic_live_*`、`_near_market_convert_live_*`、`_long_oos_end_live_*`）**直接删除，不迁移**。

## 2. 分阶段计划

### P0 验证（2026-12 内，阻塞后续一切）

只在 AquaRides 上做，每项给出明确的「能/不能」结论：

1. **Motors 类目走 Inventory**：在 `EBAY_US` 下对 Motors P&A 类目（33653 拖车钩）`createOffer` + `publishOffer` 一条新品，并挂 `productCompatibility`。结果要么可行，要么明确报错码。
2. **试迁 2 条**：`bulkMigrateListing` 迁 1 条带 fitment 的（如 188752675328）和 1 条描述 >4000 的。核对：ItemID 不变、售出记录/关注数保留、fitment 条数前后一致、描述完整、退货政策仍是卖家付 30 天。
3. **描述超长的处理**：如果试迁因 25718 失败，确认先用 `ReviseFixedPriceItem` 把描述缩到 ≤4000 再迁是否可行（复用 GrovePop 的 `<style>` 类块压缩做法）。
4. **核对 eBay Deprecation Status 页**：逐个确认上表调用的下线日期，有早于 2027-06-30 的提前排期。

> 若 P0-1 结论是「Motors 类目无法走 Inventory」：AquaRides 的 Motors 件没有 REST 替代路径，需立即找 eBay Developer Technical Support 确认官方迁移路径，并评估把这部分 SKU 转为非 Motors 类目或下架。这是唯一可能动摇整体方案的风险。

#### P0 结果（2026-12-02 执行）

| 项 | 结论 | 证据 |
|---|---|---|
| P0-1 Motors 走 Inventory | **可行**。正确的 marketplace 是 `EBAY_MOTORS`；`EBAY_MOTORS_US` 不是合法值（2004 错误的真实原因），store_profile 中的相关注释需要更正 | 临时 SKU `P0TEST-MOTORS-1` 在 33653 类目 `createOffer` 返回 201（未发布，已删除并确认 404）；两条迁移后的 offer 均为 `EBAY_MOTORS` |
| P0-2 试迁 | **2/2 成功**，ItemID 不变 | 189035613750（63700，无 fitment）→ offer 387343410011；188804229010（33653 拖车钩）→ offer 387347753011 |
| fitment 是否完整 | **完整**：38 → 38 | Trading `GetItem` 与 Inventory `product_compatibility` 计数一致 |
| P0-3 描述 >4000 | **不影响迁移**，迁移后对 6074 字符描述做 `updateOffer` 也返回 200。原定的 P3-1「先缩描述」可以取消；4000 上限可能只在新建/发布时生效，P3 发新品时再验证 | 189035613750 的 PUT 返回 200 |
| P0-4 下线日期 | **未核对**：Deprecation Status 页对自动访问返回 403，需人工查看 | — |

**P0 过程中发现的坑（P1/P2 实现时必须处理）**

1. **`updateOffer` 只要带价格字段就会结束这条 listing 的降价促销**，即使价格没变（警告 25402：“Revising bin price will end the promo sale”）。P0 中一次原样写回把 189035613750 的 5% 促销结束了，买家价从 285.83 升到 300.87，等 12/05 促销轮换后自动恢复。所有 Inventory 写路径（改描述、补政策等）都要先判断该 listing 是否在促销中；改价走现有的 `update_price_through_promotion`。
2. **价格口径不同**：offer 的 `pricingSummary.price` 是促销前原价，Trading `StartPrice` 和 Browse `price` 是促销后价格。比价和改价逻辑切换数据源时不能直接替换。
3. **迁移后的 offer 不带业务政策**（`listingPolicies` 为空），但线上 listing 的政策仍在。写 offer 时必须显式带上三个政策 ID，否则 PUT 可能把政策清掉。AquaRides 的政策 ID：运费 262397301013，退货 262619354013（Motors 卖家付 30 天），付款 262397299013。
4. **offer 的 `listing.listingStatus` 不可信**：188804229010 显示 `OUT_OF_STOCK`，但线上实际在售、库存 1（Browse 显示 IN_STOCK）。状态同步不能用这个字段。
5. **fitment 回读后不能原样写回**：`product_compatibility` 回读同时含 `productFamilyProperties` 和 `compatibilityProperties`，写入时只能保留后者（errorId 25742）。
6. **marketplace 不一致**：迁移后的 offer 在 `EBAY_MOTORS`，而现有 Inventory 代码（如 `update_price_through_promotion`）写死了 `marketplace_id=EBAY_US` 查 offer，会查不到。AquaRides 的两条试迁 listing 在 P2 完成前，自动改价可能失败（只会写入失败，不会写错数据）。

### P1 读路径（2027-01，三店共用代码）

- 新建统一读封装（建议 `src/services/live_listing_reads.py`），对外接口与现有 `fetch_all_active_listings`、`GetItem` 解析结果保持同构，调用方逐个替换。
- `listing_status_sync`、`active_listing_optimizer`、`daily_optimize`、`ebay_ad_service`、`live_listing_reconcile` 改为调用新封装。
- `GetOrders` 和 SoldList 改走 Fulfillment `getOrders`（`scheduler_daemon`、`order_source_recheck`、`get_sold_listings`）。
- **验收**：新旧两路并行跑 3 天，在线数量、价格、库存、状态逐条比对，差异为 0 后切换。

#### P1 进度（2026-12-03）

已完成 REST 读模块 `src/services/live_listing_reads.py`（17 个单测：`tests/test_live_listing_reads.py`）和影子比对脚本 `scripts/compare_read_paths.py`（只读，在各实例根目录运行，退出码 0 表示无未解释差异）。调用方**尚未切换**。

| 旧读法 | 新读法 | 比对结果 |
|---|---|---|
| `GetMyeBaySelling` ActiveList | Sell Feed `LMS_ACTIVE_INVENTORY_REPORT`（约 12 秒出报表） | 三店全量一致：主店 1445、GrovePop 492、AquaRides 202。覆盖 Trading 刊登的 listing，也包含零库存的缺货 listing |
| `GetItem` 状态快照 | Inventory `getOffers` + `getInventoryItem` | 主店和 GrovePop 抽样 105 条，无未解释差异。AquaRides 返回 NOT_FOUND（未迁移，预期内） |
| `GetOrders` | Fulfillment `getOrders` | 30 天窗口：主店 3/3、GrovePop 1/1 一致 |

比对中发现并已在模块里处理的差异：
- **withdrawOffer 下架后**，offer 的 `status` 变为 `UNPUBLISHED`，但 `listing.listingStatus` 停在 `OUT_OF_STOCK`，不会更新。现在判定为卖家下架（Completed/NotAvailable），不会被当成卖完而触发补货。
- **offer 的 `availableQuantity` 不可靠**（在线 2 件，offer 显示 1）。库存改以 inventory_item 为准，和 Trading、Feed 一致。
- **Browse `get_item_by_legacy_id` 对已结束的 listing 也返回 200**，不能用它判断 listing 是否在售。
- **已知差异**：很早以前结束、offer 已删除或换过 listingId 的 listing，REST 返回 NOT_FOUND，Trading 返回 Completed。调用方遇到 NOT_FOUND 本来就不做任何处理，没有影响。比对脚本把这类计为 `known_count`。

**下一步**：
1. 每天跑一次比对，连续 3 天，三店都要跑。
2. 比对通过后，按调用量从小到大切换调用方：`order_source_recheck` → `listing_status_sync` / `cro_relist_lifecycle` / `reconcile_live_listings` → `inventory_sync`。AquaRides 在 P3 迁移完成前继续用 Trading 读。
3. `active_listing_optimizer`、`daily_optimize`、`ebay_ad_service` 这些 `GetItem` 读的是标题、描述等内容字段，作为 P1 第二批单独处理。

### P2 写路径（2027-02，主店与 GrovePop 先切）

- 改价、库存、标题、描述统一收口到 `live_listing_writes.py`，只走 Inventory；Relist 改为重新 publish，下架改为 `withdrawOffer`。
- 删除所有「Inventory 盲区 → 回退 Trading」的兜底分支（`repricing_guard.reprice_write_channel`、`REPRICE_INVENTORY_LISTING_IDS` 等）。主店和 GrovePop 已无 Trading listing，可以先删。
- `UploadSiteHostedPictures` 分支删除，只保留 Media API。
- **验收**：每类写操作先对 1 条真实 listing 做金丝雀，再回读确认生效（注意：描述以 offer 的 `listingDescription` 为准，不是 inventory_item）。

### P3 AquaRides 存量与发布切换（2027-02 ~ 03，依赖 P0 结论）

1. ~~先缩描述~~：P0 证明超长描述不影响迁移和更新，此步取消。新品发布时如果撞到 25718，再给 `auto_technical` 模板加 4000 预算。
2. `bulkMigrateListing` 每批 5 条，迁完回读核对：fitment 条数、价格、库存、政策。先迁 10 条观察 3 天，再迁其余。
3. `store_profile.local.yaml` 中 `listing_channel` 改为 `inventory`；`motors_trading.add_fixed_price_item_motors` 换成 Inventory 发布，fitment 改用 `productCompatibility`。
4. **验收**：普查脚本重跑，AquaRides Trading = 0。

### P4 收尾与防回潮（2027-03）

- 加测试：src/、scripts/ 中出现 `ws/api.dll` 或 `X-EBAY-API-CALL-NAME` 即失败。
- 删除 `ebay_trading_client.py` 及 `real_ebay_client` 中的 Trading 方法。
- 同步到 GrovePop、AutoParts 子实例。注意：子实例本地改过的文件 `git pull` 不会覆盖，必要时用 `git checkout origin/<branch> -- <file>`。
- 更新 `ebay-api-gotchas` 相关记忆：Inventory 盲区那条作废。

## 3. 风险清单

| 风险 | 影响 | 应对 |
|---|---|---|
| ~~Motors 类目无法走 Inventory~~ | — | P0 已排除：用 `EBAY_MOTORS` 即可 |
| ~~描述 4000 上限~~ | — | P0 已排除：迁移和更新都不受影响 |
| 写 offer 结束促销 | 买家价格上涨约 5% | 写入前判断促销状态，见 P0 坑 1 |
| fitment 迁移丢失 | 汽配曝光大跌（fitment 是核心搜索词） | 每批回读条数；`GetItem` 必须带 `IncludeItemCompatibilityList` 才能看到 fitment，Trading 下线前做好基线快照 |
| 新旧读路径数据口径不一致（如零库存 OOS listing） | 状态同步误判已下架 | P1 并行比对 3 天 |
| 子实例同步漏文件 | 某店仍调旧接口，到期后停摆 | P4 普查脚本 + CI 防回潮，三个实例都跑 |
| 遗漏的调用点 | 截止日后静默失败 | 2027-06 前在三个实例各 grep 一次，加上 P4 的测试 |

## 4. 附：普查脚本

只读脚本，逐条比对 ActiveList ItemID 与 Inventory offer 的 listingId。P3 完成后重跑验收。建议把它正式收进 `scripts/audit_listing_origin.py`（当前草稿在会话临时目录，可能被清理）。
