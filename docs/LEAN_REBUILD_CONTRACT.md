# 精简版接口契约

## 进项发票的自动关联范围

- 备注中有未能对应的 PO、采购类别或项目冲突、多张单的分摊依据不完整、不同月份同额且分配不同，交财务核对。规则和发票 AI 共用该限制，不能将冲突的票改判为公司费用。
- 复核对账单只补关联当月、本批次已确认额度以内的整张发票。后台自动关联要在单据锁内重算匹配结果，匹配变化时保留原票。历史发票不因规则启用而补跑入账。

## 缺料询价与分批报价

- 采购助手按项目、物料和 BOM 行复核在询情况。旧询价缺少 BOM 行时，该项目同物料由采购核对。建单前在项目锁内重算缺口、价格依据、到期日和在询状态。
- 供应商报价收件以当前账号可办理的在询单为范围。表格抬头、文件名写有系统询价号时必须对应，未写时检查全部在询候选。已知表头只缺部分必要列时，AI 只接收未识别表头。复核同一个文件复用列位置，校验原件和识别结果。
- 仅已开启的自动登记规则可以补报。相同报价保留原行，冲突、撤回、邮箱不符、匹配不唯一或识别有疑点时留人复核。报价和收件完成状态一起提交。原手工整单替换、撤回和定标权限不变。

## 跨项目采购与人员调整

- 采购导入显式填写同一个原 PO 时，允许同一供应商跨项目分批建草稿。首单保留唯一 `code`，后续分单自动编号。跨项目单共享 `source_po`，每个原号和项目组合唯一。接口返回 `original_po`，未关联时取本单编号。预览记录原单身份，提交时锁内复核。普通新建沿用编号排重。
- `GET /api/business/purchases/original-po/` 提供历史后缀单候选，POST 接受 `items`（每项含 `id`、`original_po`、`supplier`）和 `reason`，每批 1 至 200 张。沿用供应商核对权限。只关联相同供应商、不同项目、原号加正整数后缀的有效分单，保留采购明细、原编号和历史账务，逐单审计。
- 供应商月结 `po_totals` 只汇总当前可见分单。合并收票在发票登记中同时传 `original_po` 与 `allocations`，一张进项票对应 2 至 200 笔同供应商同原号的应付分配。锁内核验每笔可收票余额和票面合计，作废保留分配记录并释放额度。已登记的进项票在 `invoices/match/` 传 `allocations`（`purchase`、`amount`，2 至 200 张同供应商已批准采购单，不限同一原号，合计等于票面）一次分配，可选单据由 `invoices/{id}/purchases/` 返回；分配后不能改挂，须作废重登。银行支出核销传原号时逐项核验已确认的结算归属。收货、库存与成本仍按分单所属项目归集。
- 关联销售单的项目仅同步本次实际变动的合同字段。项目经理只调整成员时提交 `members` 和 `reason`，不回写历史合同差异。实际修改合同字段仍需原有权限。

## 手工编号与自动编号并行（2026-11-07）

- 七类 CodeRule（item/partner/sale/project/purchase/delivery/reconciliation）的新增服务统一接受可选字符串 code；最多30字符，去首尾空白、拒绝不可见字符。非空按原文保存，不消耗计数；留空沿用自动规则，跳过包括软删除在内的已用编号。锁内检查全局唯一性，不自动改号，不支持通过普通编辑改号。
- 项目新增和编辑接受可选的项目启动日期 `kickoff_date`，由项目经理独立维护，项目排期优先采用此日期。设计等前期任务的实际日期及工时可早于签约日，发货和补充协议继续按合同日期校验。
- 销售签约接受可选 project_code，仅新建执行项目使用；已关联历史项目不得借签约改号。合同号仍为独立事实。
- 往来单位、销售、项目、采购、交付导入在模板末尾追加本单编号列（采购其后另有超 BOM 采购原因列），兼容此前表头；物料沿用原编码列。采购同分组的自编单号必须一致。新增 reconciliations 导入仅允许财务/管理员创建草稿，沿用原款项范围、附件归属、额度、财务期间锁和原服务；不确认、不付款。
- BOM十五列模板接受未使用的自编编码，须补名称/规格/单位，类别可选但选了仍校验图号与规格；已有编码只复用且校验补填资料。自动建料继续要求类别；系统没有的编码、留空的编码都会先按完整资料、图号、规格+品牌+单位复用已有物料，跨项目重复不拦截。预览回滚不占号，自编编号在预览直接显示；确认重新锁内校验。
- 物料名称、规格、品牌、单位保存原文，仅去首尾空白；比较时的NFKC、大小写与空白归一不得写回主数据。采购/合同读取已保存内容，历史归档不改写。未知或不完整厂家型号由人员核实，不推断补全。

## 产品编码与 BOM 申请信息（2026-09-11）

设备名称以销售合同原文为准，销售签约生成项目沿用销售名称；不自动拼接型号或编号。设置的“应用项目规范”沿用 `codes/{id}/configure/` 提交固定 ATM/YY/2/year 配置及原版本/原因，不提交计数、不覆盖历史编号。原文件未定义型号格式，研发型号和图号仍由研发提供。

自动编号沿用 Word 规范：项目默认采用 ATMYYNN，不以历史BOM中的AYYNN缩写定义自动规则；用户选择手工编号时按所填编号保存。历史编号不自动转换或建立同一项目映射。Excel空产品编号按规范分类建码，图号不作为物料编码；缺型号/规格与图号身份冲突需核对，不能推测补全。

`projects/bom-template/` 返回18列BOM模板（末三列“替换原编码”“购买链接”“备注”），兼容旧三/四/七列及15、16、17列。`projects/{id}/import-preview/` 接受空编码及物料信息，按完整物料身份复用或预演新建；不持久化物料、编号计数或业务记录。新模板校验通过后返回签名token，`projects/{id}/bom-import-confirm/` POST `{token}`，绑定当前用户、项目和BOM版本，30分钟有效；锁内重新解析物料并原子保存BOM，以token派生幂等键。既有编码的补填资料不得覆盖主数据；多个相同候选取名称一致、最早建立的在用物料并在 material_hint 写明；唯一例外是品牌：已有物料品牌为空而文件填了品牌时，确认在同一事务内补填（material_action「沿用已有物料，补填品牌」，审计写物料修改），已有品牌须与文件一致。编码留空且身份字段相同、只差品牌时，若恰有一条无品牌物料则补填并复用，多条则要求填写编码，不重复建料。仅补品牌、BOM 行无变化时确认不提升 BOM 版本。旧模板继续使用原BOM修订确认。既有编码所填名称、品牌、单位、类别与主数据不同不再拒绝，按主数据使用并在行上返回 `material_hint`；填写的编码系统里没有（含停用、已删除）而同图号同版本（忽略大小写）已有物料时：名称一致按该物料使用（material_action「按图号使用已有物料」，`material_hint` 写明表中编码与系统编码），名称不同或该物料已停用返回行错误并写出系统编码，不新建物料；建料时图号版本冲突的字段错误写出占用物料的编码和名称（停用的注明）。所填规格或图号/版本与主数据的非空值不同仍拒绝（多半是编码填错）。编码留空且无完整身份匹配时，按建料的疑似重复口径（同单位、同品牌、完整规格归一相同，名称相同或品牌非空，图号/版本无明确冲突）查找：恰有一条在用物料则复用（material_action「按型号复用已有物料」，附 `material_hint`），多条要求填写编码；名称不同且品牌为购买渠道（淘宝、京东、外购等固定名单）时不自动复用，返回行错误并给出两种处理方式。导入不提供 `duplicate_reason`，独立建码仍在基础资料中办理。同一文件内同物料同单元的重复行不再报错：数量并入首次出现的行（该行 `merged_rows` 列出被并入的行号、`quantity` 为合计），被并入的行 `bom_action` 为 `merged`、带 `merged_into`，不提交修订；新增/修改/不变按合计数量判断，变更说明与申请信息取先填写的值。`summary` 增加 `merged` 与 `new_materials`（本次新建物料数）。

新18列（及15、16、17列）模板逐行收集物料和BOM校验错误，`errors`包含文件行号及中文原因；`lines`保留所有非空原始行及解析成功的展示信息，`validation_error`标记该行已发现的问题。失败时仍返回可核对的明细，`can_import=false`且不签发token，整批预演回滚；成功行中的临时新物料ID不对外返回。确认仍在锁内重验，不能凭展示明细绕过校验。页面选择文件后立即打开预览窗口，显示处理中、读取失败或校验结果；关闭、切换项目或BOM版本后忽略旧请求结果。

物料新增 product_category（11/12/13/19/21/22/23/29，可空兼容旧记录）、drawing_number、drawing_revision；specification为型号/规格，品牌独立。编码留空时选择类别自动按两位类别＋年份（无图固定99）＋六位流水生成，仍允许手填唯一编码。有图要求图号，分类产品要求型号/规格；同图号同版本不得重复建码，分类产品的版本身份字段禁止覆盖。CodeRule产品计数沿用事务锁，普通编号新增 YY 日期格式；新安装项目默认 ATMYY＋两位流水，每年重置，已有规则不自动覆盖。

BOM写入/读取新增 required_date、application_date（可空日期）、applicant（80字符纸面申请人）；demand、BOM列表和导出关联返回物料图号、版本、产品类别。日期和申请人仍受BOM版本校验并记录审计；旧模板不修改新字段。模板字段、原表归属及兼容说明见 [BOM_PRODUCT_CODING.md](BOM_PRODUCT_CODING.md)。不增加新的可编辑采购/库存/资金派生账。

## 本轮经营管控补充（优先于旧描述）

- manager 的项目范围为负责或参与项目；admin/purchaser/warehouse/finance 兼岗按岗位保持全局作业范围。报表独立授权仍为只读，返回 `can_open` 标记可进入原项目的行。
- 项目和采购返回 `can_manage`；按具体动作的岗位集合判断范围，兼任财务或仓库不会将全局读取权扩展为经理的全局审批权。
- 普通采购批准允许 `reason`，创建人或最后提交人不能自批。管理员自批须原因并记 `self_approval`；预付款确认使用相同人员隔离约束。
- 日常确认动作的 `reason` 选填，不填时服务端写入缺省说明（动作名）并进入审计：采购收货与隔离品合格入库、领料与按 BOM 批量领料、收付款登记、批准采购、更新到货计划、期初库存、补充收付凭证、核实银行户名、登记/认领/匹配银行流水、发起与确认对账、月结确认、归档采购合同、销售报价、交付验收、完工估算、设置专业主管，以及任务开始、完成和登记工时。纠错与取消类动作仍必填原因：退回、取消余量、采购修改、隔离退回、盘点、退料、采购退货、退款、冲销、作废、取消费用、退回未认领、撤销匹配、更正开始/完成日期、改计划日期、调整到期日；管理员批准本人申请的采购、核准本人发起的预付款，按实际填写内容判断，不能用缺省说明凑数。
- `POST /api/core/company/1/period-lock/`：`locked_through`（日期或null）、`expected_revision`、`reason`；仅管理员，幂等及版本校验，读接口返回截止日/版本。资金、工时、收货补录及旧款项变动执行期间检查，修改截止与进行中的写入互斥。
- `purchases/{id}/contract-preview/?version=current|N`：当前资料或历史归档，默认最新归档；返回 `snapshot_hash/archived_version/signed_document/versions`，另返回 `latest_archived_version`（最近归档版本号，无归档为 null）与 `changes_since_archive`（最近归档与当前采购资料按物料编码汇总比较的变化说明：有效数量（数量−已取消）、单价、明细交期、新增物料、整单交期与付款条件，无变化或无归档为空列表，供换版改单后提醒重签）。`archive-contract/` POST `expected_snapshot/document/delivery_address/reason/confirmed=true`，仅采购权限、批准后可归档，附件须属于本采购合同，主体资料须完整，版本不可覆盖。`contract-info/` POST `code?/order_date?/project_code?/buyer_name?/buyer_address?/buyer_contact?/buyer_phone?/supplier_contact?/supplier_phone?`：`code` 为合同号即采购单号（最多30字符，不与其他采购单含已删除的重复，也不能用别的采购单改掉的旧号，默认名称的应付款项同步改名，不使已确认的付款授权失效），`order_date` 为下单日期（不晚于今天）；其余为采购权限按单改写合同上的项目号、甲方信息和乙方联系方式，存 `PurchaseOrder.contract_info`（未提交的项保留原值，空串或与默认值相同即恢复为项目编号、公司资料）；已取消拒绝，草稿与待批准单仅建单人和采购审批岗位可改，审计 `purchase.contract_info` 记录前后值。预览返回 `project_code`、`buyer.contact`，另返回 `contact_default`（本人最近一次填写的联系人和电话，只供表单带出，不进快照）；合同编号、下单日期和甲方名称变化计入 `changes_since_archive`，联系方式不计。
- `reconciliations/supplier-monthly/payment/`（仅财务/管理员）GET `supplier/month` 返回当月已确认结算对账单的可付额度、到期批次、不可付原因、未核销的银行支出与付票、已付各方式合计；POST `supplier/month/payments[]/orders[]` 与选填 `reason`，每笔付款给 `method/amount` 加 `bank`、`bill` 或 `date/account/reference`，两边合计须相等，逐笔走原付款与核销服务，任一失败整次回滚，写 `supplier.monthly_pay` 审计。`payment/read/`（同权限，multipart `supplier/month/file`）识别银行回单与承兑票据，返回 `lines[]`（`method/amount/date/account/reference/source/warnings`）与 `skipped[]`，只读不写入，AI 只收到文件本身。月度对账 GET 另返回 `paid_methods`（当月净付款按方式汇总，冲销计入原方式，不进快照）。
- 采购分工：`standard_purchaser`、`custom_purchaser` 各只办一类，规则集中在 `services/buy_kinds.py`（`item_kind`、`limited`、`scope`、`Viewer`、`split`）；`purchaser` 为未分类老账号，两类都能看，接口拒绝新授予。`PurchaseOrder.kind`、`Inquiry.kind`、`SupplierStatement.kind`（空为分类前合对）取 `standard/custom`。`purchases/`、`inquiries/` 建单含两类物料时拆成两张，返回第一张并附 `split: [{id, code, kind_label}]`；限一类的人选了另一类物料返回 403，读取另一类单据返回 404 或 403。新增涉及采购单、采购价、供应商应付或发票的读取接口必须按类别收窄，由 `test_purchase_kinds` 的全接口扫描守住。`supplier-monthly/` 及 `check/uncheck/payment/compare` 接受 `kind`；不带时只有一类就用那一类，两类都有的查询取第一类、写入返回 400；列表每家每类一行。
- `reconciliations/supplier-monthly/` GET `supplier/month` 返回期初、收退货、净付款、期末及快照哈希；POST 同参数加 `expected_snapshot/counterparty_balance` 与选填 `reason`（缺省“月结确认”），财务确认零差异并按原应付生成授权，返回 `reconciliations/requires_advance_review`。有预付负余额时记录核对但不自动抵扣或核准新增付款。Reconciliation 的 `settlement_month` 非空时余额口径为该月收退货净额减已付，核准额度同时受当前可结算额约束。GET 不带 `supplier` 时返回当月全部有往来或有余额的供应商（`rows`：各项合计、`active` 当月有无往来、`status` 为 `pending/confirmed/changed`、`check_hash`），可带 `file_format` 导出；金额按读取人项目范围，状态按全部项目判断。`supplier-monthly/check/` POST `supplier/month/expected_snapshot(=check_hash)/reason?` 登记“已对账”，`uncheck/` POST `supplier/month/reason` 撤销，均限采购员、采购经理与管理员；只作标记（`SupplierStatement`），不生成对账单或付款授权。确认月结时同时登记标记。标记后期初、收退货或本月对账单以外的付款有变化即为 `changed`，按本月对账单付款不算变化；发票登记或作废也不算，`check_hash` 不含发票。先对账后开票：`check` 不要求发票，返回 `linked`（顺带关联的先到发票张数）和 `to_invoice`（还应开票金额）。
- `PurchaseOrder.order_date` 为实际下单日期，新建缺省当天，升级时取原建单日；历史采购价排序、协议价有效期、供应商价格指数和补录收货原因判断均按此日期。
- `items/similar/?name=&specification=` 以名称包含或完整规格的空格/全角归一值查找候选，仅供提示；不改写原始名称和型号。建料时同单位、同品牌、完整规格近似且名称近似或品牌非空的疑似重复需 `duplicate_reason`，已有明确不同图号/版本除外；无规格时沿用完整身份重复检查。人工确认独立建码记审计，不自动合并。
- `purchases/{id}/warranty/` GET 原收货批次与事项历史；POST 新增 `receipt/date/quantity/description`，处理 `case/expected_updated_at/status/response/replacement?/returned?/expense?`。更换须真实同物料同供应商收货，退货关联原批次，费用须同项目费用且金额可读岗位才可关联。可报修数量 = 收货数 − 该批次已退货 − 待处理报修；同一退货流水或费用不能关联多张质保单；关联退货数量不得超过本单报修数量。
- `reports/?view=cash30|aging|late_purchase|stale_stock&page=&page_size=` 为全公司固定只读关注明细，独立于项目筛选；沿用报表授权。冲突响应可带 `actions[{label,path}]` 指向原单。

功能与验收边界见 [OPERATIONAL_HARDENING.md](OPERATIONAL_HARDENING.md)。

根路径 `/api/business/`；需要 Bearer JWT。列表采用 `count/next/previous/results`，默认 20、最大 200 条，使用 `page` 和 `page_size`。业务写入为 JSON 对象；除基础资料 PATCH 外均为 POST。所有业务写入提供 `Idempotency-Key`，相同键和相同数据回放一次结果；数据改变必须换键，每次回放重新授权。

日期 YYYY-MM-DD；业务表单默认日期与“今天”的判断统一使用 Asia/Shanghai，与服务端一致，不随浏览器时区改变。金额两位小数、数量三位小数的十进制字符串。错误：400 输入校验、403 无权限、404 不存在或不在范围、409 状态/并发冲突。界面展示服务端原因，不自行算账作为事实。

## 管理员删除与已删除记录

- `POST /api/business/record-deletions/`：`resource`、`ids`（1～1000个不重复的正整数，所有支持删除的资源使用同一上限）、`reason`（必填，最多500字），必须提供 `Idempotency-Key`。仅管理员含兼任管理员可调用，每次回放重新检查启用状态和权限。单条与勾选批量共用此接口；事务内按编号锁定，关联检查与业务写入互斥，任何一条拒绝则整批回滚，不留下删除审计或成功回执。成功返回 `{count, records:[{id, mode, documents?, cascaded?, kept?, kept_count?}]}`：`documents` 为随单据一并删除的附件数，`cascaded` 为随项目移出列表的子单据数（按资源计），`kept` 为仍在办而保留在原列表的子单据（label、reason，最多列 100 条，`kept_count` 为总数）。
- 删除关联检查拒绝时返回409，`detail`显示第一条被拦记录的业务编号、名称和原因，另有被拦记录时写明条数；BOM包含物料编码、名称、单元及项目编号。服务端检查完整批后一次返回全部被拦记录 `blocked:[{id, label, reason}]`（id 为字符串），`blocked_id` 为其中第一条，仅用于定位本次已选记录，不是列表序号。拦截原因写明具体单据（项目编号、销售单号、采购单号、款项名称等，最多列 3 个）。确认框列出全部被拦记录及原因、自动定位并高亮，支持按编码、名称或单元搜索；管理员可点“去掉这 N 条，只删其余 M 条”把被拦记录移出本批后重新提交，系统不自动跳过任何记录。
- 支持物料、往来单位、销售、项目、BOM、采购、库存余额、库存流水、应收应付及费用、收付款、对账、银行流水及匹配、任务、交付、工时、附件和用户。公司资料、编号规则和审计日志不提供删除入口。
- 未被使用的普通记录调用原有软删除；采购草稿同时软删除自有明细；BOM沿用原移除服务，仍检查领用和在途采购。执行中的关联项目、已签约销售及尚待收货的采购须先完成或取消业务；已结项/取消项目与相关销售及已收货采购、已取消的采购、已完成任务可移入历史。在办项目的已收货采购禁止移除，旧版已归档的在办项目非取消采购仍可在列表、搜索及导出中按原权限核对，保留历史归档审计。采购搜索支持项目编号。归档时保留原始事实及子记录。
- 单据自有的附件不拦主单：草稿或已取消销售单、草稿采购单、未使用项目删除时，未被引用的附件随主单一并软删除，各自写一条 `record.delete`（`detail.via` 指向主单）；附件已作为收付款、补录凭证、对账单、补充协议或归档采购合同依据时拒绝，提示写明文件名。
- 物料和往来单位（mode=`disable`）：从未被引用的直接软删除；只剩历史引用的停用并移出列表，不置删除标记，编码和图号继续占用，原单照常引用。物料与资料维护同一口径，已移除的 BOM 行、已删草稿的采购明细、零库存行都算历史引用；往来单位只看现行单据。仍在办的拒绝并写明单据：物料在未结项/未取消项目的 BOM 中、在未收货完毕/未取消的采购单中、或库存不为零；往来单位是未结束项目的客户、有未取消且项目未结束的销售单、有未收货完毕/未取消的采购单，或其采购应付、所属项目应收余额不为零（含待退款）。停用归档后普通编辑接口拒绝（409，须先恢复）。
- 已取消或结项的项目移入已删除记录时，项目下出现在跨项目列表里的子单据随项目一并处理：销售单、采购单、任务、工时、应收应付及费用、收付款流水、对账单各按自身删除规则逐条处理并写 `record.delete`（`detail.via` 指向项目），项目的删除审计记 `cascaded` 计数。仍在办的子单据（如取消后待退款的款项及其流水）不随项目隐藏，保留在原列表并在结果 `kept` 中列出。BOM、交付和附件只在项目页内出现，不另记删除，从已删除记录打开原项目仍可查看；库存流水和银行流水不随项目隐藏。
- 仍在办理的记录拒绝移入“已删除记录”，整批回滚：应收应付或费用余额不为0（含已取消但待退款）或有草稿对账；收付款流水所属款项余额不为0；对账单为草稿，或已确认但仍有未使用核准额度（需先作废剩余额度）；银行流水未作废且待复核户名或仍有未认领/未匹配金额；银行匹配所属银行流水仍在办；交付批次在项目未结项/未取消时未验收，或已验收但仍在质保期内（质保最后一天仍算在办）。项目已结项或取消后，其交付可整理。
- 已验收（warranty）项目的 BOM 行拒绝删除，提示“项目已验收，BOM 已锁定”。
- 未在办理的库存、资金、工时、对账、银行及交付事实仅移出默认列表，原记录不置删除标记，不改变库存、余额、授权额度、成本或报表。业务错误仍用原冲销、更正、取消动作；锁定期间也允许这种仅列表整理。非零库存行拒绝整理；零库存行隐藏后再次收货会自动显示。用户删除为停用并隐藏，保留人员身份及历史，原用户名不能再次使用，禁止删除当前登录账号。已被业务使用的附件保留原文件和鉴权下载。
- 已整理的款项在冲销、合同或售后更正等合法业务动作后重新产生非零余额（含待退款）时，自动恢复该款项及相关已整理收付流水的列表显示；追加关联原删除审计的 `record.restore`，保留原删除记录和全部资金事实。同键重放不重复恢复，不开放普通用户的手动恢复权限。
- `GET /api/business/record-deletions/?resource=...&project=...`：仅管理员，标准分页，`project` 可选，附件历史也支持 `sale` 或 `purchase` 过滤当前单据。返回原审计记录的操作人、时间、原因、删除时快照与处理方式；不会保存密码。删除索引直接复用 `AuditLog(operation=record.delete)`，不新建账本或重复状态字段。普通列表及列表导出排除已整理记录；详情和原始业务计算继续读取事实。用户列表排除已删除账号，普通编辑接口不能重新启用已删除账号。“已删除”指存在删除审计且其后没有恢复审计。
- `POST /api/business/record-deletions/restore/`：`resource`（`users`、`items`、`partners`）、`id`、`reason`（必填，最多500字），需 Idempotency-Key，仅管理员。只恢复删除时仅停用的记录：当前处于已删除状态的账号，以及停用归档的物料和往来单位；写入 `record.restore` 审计（关联对应删除审计、恢复时快照，不含密码），删除审计保留。恢复后重新出现在列表但保持停用，由管理员确认角色（账号）或核对资料（物料、往来单位）后在编辑中启用；可再次删除、再次恢复。从未被引用而软删除的物料和往来单位没有可恢复的记录，返回404。已删除记录列表返回 `restored/restored_at/restored_by`，页面显示处理方式及随哪个项目或单据一并处理。
- `GET /api/business/data-checks/?category=&page=&page_size=&file_format=`：仅管理员的只读历史数据核查清单，六类：同一款项重复登记的银行收付款、认领与手工登记重复、疑似重复的银行记录（同账户、同日期、同金额且含手工录入）、华夏流水号不同写法的同一笔（同账户、同一银行日期的核心流水号与“日期:核心流水号”，不比金额，与手工登记查重同一身份）、采购质保关联异常、已删除但仍在办的记录。返回各类计数与当前类别明细（记录类型、编号/标题、项目编号、金额、问题说明、原单路径），可导出 CSV/XLSX；不修改任何数据，由财务或采购在原单上用冲销、作废、取消等动作处理。
- 所有支持管理员删除的业务列表（含BOM、用户、项目附件及销售/采购附件弹窗）支持跨页保留勾选及全选当前筛选结果，单批最多1000项；超过时明确显示选择前1000项。表头复选框仅作用于本页；更换筛选、项目、资源、附件归属或刷新清空旧选择。分页列表按当前筛选及当前单据范围读取选择列表，切换上下文后忽略迟到响应，不把全选解释为删除未展示的整个数据库。
- 页面逐条“删除”和“批量删除”均展示具体记录，要求填写原因并勾选确认；账款类在办记录会被拒绝，并提示下一步。“已删除记录”可查看快照，对保留的原始流水可继续打开详情。此入口仅管理显示与留痕，不提供一键清库或绕过关联检查。

## 表格导入导出

- BOM页面导出按明确范围执行：已选项导出所有勾选的稳定BOM行，筛选结果导出当前品牌/单元/类别/搜索/仅看缺料条件下的所有行（含其他分页）。筛选变化不清除采购选择；存在筛选外勾选时明确提示，可选择只导出当前筛选结果。未选中或零结果不能回退成整个项目导出。
- `POST /api/business/bom/export/` 接受 `{project,ids:[BOM行ID],file_format:xlsx|csv,layout?:standard|purchase|import}`（layout 默认 standard），只读且不产生审计、幂等回执或业务写入。沿用BOM读取岗位并集、项目范围和已删除记录过滤，最多20000项；空/重复/无效行号拒绝，任一行不属于当前项目可见集合则整份拒绝并提示刷新，不静默导出其余项。POST避免跨页全选受URL长度限制；服务端重新读取物料与BOM，不采信客户端业务内容。原GET导出仍沿用列表筛选。
- BOM Excel/CSV统一输出项目编号/名称、物料编码/名称、规格、图号/版本、中文产品编码类别/物料类别、品牌、单元、单位、需求数量、需求/申请日期、申请人、变更说明及购买链接；不再包含权限标记、内部ID或更新时间。同料不同单元保留独立行，编码按文本保留前导零，数量可求和，文本仍执行表格公式转义。该文件（standard）用于核对/询价；purchase 在需求数量后追加已领、在途、其中待批采购、可用库存、缺料、其他项目待领，口径与采购缺料视图一致；import 按16列BOM导入模板列序输出（变更说明与替换原编码留空，空类别不写“未分类”），修改后可直接走BOM导入预览回导。

- `{resource}/import-schema/` GET 与模板共用有序字段定义，返回 `columns[{key,label,table_keys,hint,required,example}]`、`title/entry/note/instructions`，沿用对应导入权限。模板及预览统一中文列名、列序；引用列明确填写编码、人员姓名或账号、ID，并映射页面显示名称。状态、派生余额、自动编号不作为新增输入。
- 全部13类通用模板及BOM模板共用填写说明生成器。Excel下载包含“数据”与“填写说明”页，数据页只有表头，表头附字段提示；示例只位于说明页。`import-template/` 和 `projects/bom-template/` 的 `file_format=html` 下载可独立打开、打印的填写说明，沿用原模板权限。CSV仍仅含原始数据表头。员工操作说明见 [导入模板填写说明](IMPORT_TEMPLATES.md)。
- Excel固定枚举使用中文下拉（产品编码类别、标准/非标、往来单位类型、任务六阶段及里程碑节点、采购账期、结算方式、对账类型），选项复用导入允许值；单位为允许自由输入的常用选项。数据单元格含输入提示，红/黄/蓝表头分别表示必填/条件必填/可选，行内可判断的必填空格以条件格式标红，范围为第2～1001行。数据页不预填默认值、示例或公式单元格，不新增工作表，不改变表头和CSV内容。`import-schema/`列说明增加`options`与`allow_custom`用于描述填写方式；下拉及提示不替代服务端权限、项目事实与业务规则校验。
- 全部14类模板（13类通用及BOM）默认打开原“填写说明”页，保留说明标记及工作表顺序；“开始填写”和逐字段链接为工作簿内跳转，指向“数据”页第2行。说明元数据增加`quick_start{prepare,minimum,example}`，列说明增加`source`与`cell`；页面、Excel和HTML共用准备资料、最少填写内容、资料出处和场景示例。编码、账号、电话、图号、流水号及记录ID等输入列设为文本格式。模板与HTML说明使用中文业务文件名；不引入人员或业务记录候选数据，不改变解析列、权限、校验或确认事务。
- 新模板保留旧版列头兼容，按匹配模板的字段映射读取，不按新位置解释旧文件。标准件/非标件、往来类型、任务阶段、采购账期、结算方式和对账类型可填写页面中文值，兼容原英文值。预览 `rows` 始终按文件行展开，`row_count` 为文件明细数，`count` 为待创建记录数；采购按分组创建草稿而不折叠预览行。
- BOM 模板为18列（物料编码、单元、需求数量、变更说明、需求日期、申请日期、申请人、物料名称、规格、图号、图档版本、产品编码类别、品牌、物料类别、单位、替换原编码、购买链接、备注），支持CSV/XLSX及HTML填写说明下载，兼容原三/四/七列及15、16、17列模板；已有编码的物料资料只校验不覆盖（品牌、购买链接为空时可补填），新物料规则见上文“手工编号与自动编号并行”，已领、在途、库存和缺料仍由业务计算。

- 业务列表 `{resource}/export/?file_format=csv|xlsx` 使用原列表全部筛选结果，忽略分页，最多20000行；沿用 queryset 项目范围及序列化金额过滤。采购按明细展开。附件列表仅导出元数据，附件内容仍走独立鉴权下载。设置不属于业务表格导入范围。
- `reports/?file_format=csv|xlsx` 导出全部筛选项目明细与合计，沿用管理员/总经理报表授权。金额为 CNY 含税经营口径；XLSX 的金额、数量列在不超过 15 位有效数字时写为数值单元格便于求和，超出的仍存文本以免 Excel 截断精度；编码、账号、流水号始终为文本。CSV保存原始十进制字符串。Excel读取CSV时应按文本导入编码/大金额列，以免软件自动转换前导零或长数字。危险公式前缀转义为文本；纯数字（含负号）不是公式，不加前缀。
- items/partners/sales/projects/purchases/tasks/stocks/moves/entries/payments/time/deliveries/reconciliations 提供 `import-template/` GET（file_format同上，另支持html填写说明）、`import-file/` POST multipart单个file、`import-confirm/` POST JSON `{token}`。CSV为UTF-8；XLSX接受原单工作表，或“数据”加带固定标题标识的系统“填写说明”页，始终只导入数据页；未知或额外工作表拒绝，不静默丢弃业务数据。数据禁止公式，文件5MB/1000行上限，严格使用模板列。物料和业务单据关联使用编码，标注ID的列从列表导出获取；人员列可填姓名、登录账号或姓名（用户名），精确匹配，重名（含停用人员）或姓名与他人账号冲突时拒绝自动选择。显式姓名（用户名）必须同时匹配同一人。成员支持中英文分号；旧版账号表头及列序继续兼容。
- 预览返回 count/rows/errors/can_import/token/note，在事务内调用现有服务校验后回滚；错误按文件行号展示。确认凭据绑定用户/模块、30分钟有效，签名凭据保存预览解析的人员ID；确认重新解析并比对，拒绝人员对应关系变化，再按原服务重新授权和校验，任一行失败则全部回滚。同一token的重试或并发确认使用同一ActionReceipt，返回同一结果；新文件应重新预览。
- 通用导入按资源、业务归属和规范化内容计算摘要，忽略文件名、CSV/XLSX格式、行序和等价数字写法。预览可返回 duplicate_import 提醒，确认在事务内加锁重查；确需新增相同内容时显式提交 allow_duplicate=true。成功回执是唯一防重依据，失败批次不留成功记录；不向其他操作者展示原回执、人员或结果详情。确认可携带 Idempotency-Key，与预览 token 双重防重。多项目导入在逐行操作前按稳定顺序锁定全部关联项目、物料和人员；工时人员锁与单笔登记、更正保持一致，等待结束后重验权限和费率，每日24小时限制继续互斥校验。确认错误回填文件行与字段，可下载标注文件后重新预览。BOM维持原版本校验，银行流水使用下述独立交易防重规则。
- 导入反馈仅增加展示数据：错模板可返回 template_hint（code/title/entry）；errors 可带 fields 字段定位，rows.matches 展示已授权且通过校验的姓名与账号；有错时 error_file 返回带批注的 XLSX（name/content，content 为 Base64）。错误文件保留原表头、空行及文本，不含可执行公式；重传仍走原预览和确认校验，不根据批注放行。BOM 两种模板也使用同一反馈规则。损坏或加密的 XLSX 返回中文400；人员引用错误定位到对应人员列；物料同一行互相独立的字段错误一次报全（类别无效时只报类别）。期初库存的单笔登记与批量导入入口位于设置 → 管理员初始化，原管理员权限不变。
- 物料/往来单位与采购由采购权限新增；销售/项目/交付由对应经理权限新增；任务按阶段授权，生产经理仅导入参与项目的装配、调试，项目经理可导入六阶段任务；期初仅管理员；领料由仓库权限；费用、收付款和业务对账草稿由财务权限；工时仅对应专业主管或有权限的项目经理/管理员按人员代录，员工不能自录，与单笔登记同一权限。期初库存原因、收付款/工时/领料说明及对账核对说明可空，留空沿用原服务的默认说明；收付款导入的结算方式留空按银行转账（bank）保存。采购填写原 PO 时同分组按项目分别建草稿，未填原 PO 时同一分组号合为一张草稿，每张草稿内单据信息必须一致。销售/采购不自动审批签约；应收应付由原合同采购产生；退款、冲销、盘点、更正仍从原记录操作。预览不产生持久业务记录、审计或编号计数变更。

## 平台接口

面向用户的错误提示使用中文；字段键、错误代码、状态码、限流等待头和恢复操作链接保持原协议。导入错误按当前模板的中文列名及文件行号展示，保留实际账号与业务编号，不直接展示模型名、内部字段名或异常对象。未知英文网络/页面异常使用中文处理建议；详细升级异常保留在日志中。

`GET /api/core/setup/` 仅管理员读取首次配置状态、现有公司和编号规则；`me` 返回管理员的 `setup_required`。仅首次 `init_system` 新建公司时标记待配置，旧安装迁移默认不要求重做。

`POST /api/core/setup/` 提供 Idempotency-Key，提交 display_name、old_password、new_password、company{name,address,phone}、team（可空，最多50位，复用用户字段）、codes（仅变更规则，id及原configure完整字段）、confirmed=true。公司、管理员密码、人员、规则在同一事务提交；同公司锁阻止重复初始化，完成后其他新请求409。密码只做校验及哈希存储，不进入审计/回执；旧JWT撤销，重新登录。向导不创建业务台账、示例库存或订单。

账号支持兼任多个固定角色：用户管理接受非空、无重复的 `roles` 数组，最多十一项，仅允许现有十一种角色；`me`、人员目录和用户列表返回 `roles`。人员目录仅返回启用人员的 `id/display_name/username/role/roles`，姓名为空时显示用户名；业务选择项显示姓名（用户名）以区分重名，仍提交人员ID，不返回成本、密码等敏感信息。旧 `role` 字段兼容单角色请求，提交该字段且未提交 roles 时替换为单角色。已有账号保留原角色，新增兼岗字段默认为空，不变更历史审计或业务负责人。

授权按业务角色集合合并，不通过主角色推断。销售读权限可合并财务读权限，但没有 admin/manager 时只能修改本人销售单；销售兼成员沿用项目成员范围。菜单、金额过滤、附件下载及幂等重放均检查有效角色。总经理报表仍需具备 manager 并显式授权，admin 默认允许；最后启用管理员保护也检查兼岗角色。用户修改审计保留角色集合前后值。兼岗不改变原有按操作人身份执行的审批限制。

项目金额读取也独立按动作范围合并：manager 只读负责或参与项目的合同金额、成本、款项、工时费率与敏感项目附件；兼任 purchaser、purchase_manager、warehouse 不扩大上述范围。采购岗位仍可按其权限跨项目读取采购价格与采购合同，purchase_manager 的预算摘要保持材料范围；admin、finance 的全局金额读取不变。列表、详情、导出、工作台和月度汇总共用此规则。列表成员判断可复用本次查询的预取结果和本次请求的金额范围，不把读取缓存作为后续写入授权。

### 十一岗位职责扩展（2026-09-12）

新增 `purchase_manager`、`mechanical_engineer`、`electrical_engineer`、`production_manager`，原七岗职责保留，完整分工见 [ROLE_RESPONSIBILITIES.md](ROLE_RESPONSIBILITIES.md)。下列职责扩展同步适用于下文对应接口的角色说明：

- 采购经理加入采购读写及普通/超预算批准、退回、合同归档、供应商/物料维护和工作台待审批集合，可跨项目处理采购。本人申请不能审批，不获得项目管理、完整成本、销售、预付款核准、收付款或库存写入权限。
- 机械/电气工程师可维护共享物料（含编码与表格导入），只对参与项目维护 BOM（含影响预览、增改删除、导入预览及确认）、上传/下载项目技术附件、查看本人任务及工时；被指定为专业主管后可确认其负责专业任务并代录/更正人员工时。不能维护供应商或因工程岗位访问其他项目、采购合同、资金/成本、项目预算/派工/结项。两个工程岗位共用工程权限，无专业独占BOM行。
- 项目与BOM行返回 `can_edit_bom`，采购返回 `can_approve`；按动作所需角色计算项目范围，不能用全局采购读取权限代替BOM编辑或项目管理权限。原 `can_manage` 保留项目管理含义。
- `purchases/{id}/budget-check/` 对不具有完整金额读取权限的采购经理返回 `scope=purchasing/configured/over_budget/snapshot/purchase/purchase_amount/purchase_net/materials_budget/materials_occupied/warnings`。材料超额可显示金额，非材料超额仅提示项目负责人复核，不包含人工/费用/总预算/总成本。审批快照仍来自完整核算，普通批准失败提示同样裁剪；批准时服务器继续对全部预算、当前快照及人员分离检查，未放宽门槛。
- 生产经理只在参与项目创建装配/调试任务，管理装配/调试/安装/售后派工、完成及团队工时。项目返回 `can_manage_production`、`can_register_service`；任务返回 `can_manage`、`can_cancel`、`can_reopen`；工时返回 `can_amend`，均按动作所需角色和项目范围计算。任务 `can_manage` 表示该任务的管理权限，不授予项目管理；项目原 `can_manage` 仍只表示项目管理。取消/重开还需符合阶段、交付与收费约束。角色撤销或移出项目后，幂等重放仍重新授权。
- 账户前向迁移只扩充合法枚举与约束，不改变已有角色或数据，不新增 Role 表及权限树。首次安装团队、用户管理、角色筛选、目录、角色回显和多岗位授权均支持十一岗。

`/api/auth/login/` 接收 username/password 及可选 remember（默认 false，true 时 refresh 有效期延长至 30 天，access 保持 15 分钟），返回 access/refresh；`refresh/` 接收 refresh；`me/` 返回 id、username、display_name、role、roles、management_reports；`directory/` 返回启用人员 id/display_name/role/roles 数组。`password/` 接收 old_password/new_password，修改后令牌撤销，重新登录。`logout/` POST 可带 `{refresh}`，不要求登录态有效：请求头 access 有效时吊销它，并只吊销同一账号的 refresh；access 缺失或已过期时直接吊销所带的有效 refresh；始终返回 200。吊销记录存缓存，到令牌原有效期为止。

`/api/auth/users/` 管理员 GET/POST，`users/{id}/` GET/PATCH：username、display_name、roles（兼容旧 role）、hourly_cost、is_active、password、management_reports。新增必填非空密码；管理员创建/重设密码及首次向导添加人员不限制密码长度、常见密码或字符组合。页面支持本地安全随机生成20位初始密码，也可手动设置；编辑时不提交密码则保留原密码。密码不回显、不入日志/审计，仅哈希存储。用户后续在“设置 → 我的账户”自行改密，仍校验原密码与新密码强度（至少12位等），所有密码校验提示固定中文，不新增强制改密流程。新增与修改沿用业务写入的幂等链路：必须带 Idempotency-Key（缺失 400），同一标识重试回放首次结果（新增仍返回 201 与同一用户，不再报用户名重复），数据不同返回 409；回执只保存加盐后的密码摘要，不存明文。不可移除最后管理员。management_reports 默认为 false，包含 manager 角色时允许设为 true；管理员自动可看经营报表。授权更正留审计，me 返回本人此开关，不接受用户自行更改。

APP_ENVIRONMENT=production（默认）时，登录保持每IP 10次/分钟，另按提交的用户名累计密码登录失败：15 分钟内失败 10 次即暂停该账号密码登录 15 分钟（期间密码正确也返回 429 及 Retry-After，提示联系管理员重置；不存在的用户名同样计数，响应一致），登录成功清零，企业微信登录不受影响；`/api/auth/users/` 返回只读 `login_locked_until`（锁定截止时间或 null），管理员可经 `users/{id}/unlock-login/` POST（Idempotency-Key，审计 `user.unlock_login`）解除，不改密码；任何途径重设或修改密码（网页、本人修改、`changepassword`）提交后同时解除；管理员本人被锁时在服务器执行 `manage.py unlock_login <用户名>`；有效且未撤销的令牌刷新使用独立的每账号30次/分钟限制，无效、停用或已撤销令牌的刷新使用独立的每IP 10次/分钟限制。刷新先验签并检查账号状态，不能使用伪造账号标识切换限制桶。development关闭上述登录、账号失败锁定及刷新限流，其他环境值拒绝启动。Compose/安装器通过 LEAN_ENVIRONMENT 设置该值，默认 production；发布时不得沿用 development 配置。DEBUG 独立且默认关闭。

## 经营报表

`/api/business/reports/` GET，管理员或 management_reports=true 的 manager 可读，其余角色 403，每次请求核对当前授权。参数 search（项目名称/编号，最多150字符）、status（项目状态，留空全部）、risk（over_budget/overdue/unbudgeted，留空全部）、page（正整数）、page_size（1–200，接口默认20）。响应 summary/count/page/page_size/results/generated_at/filters；summary 汇总全部筛选结果，不仅当前页。前端统一默认每页20条，可选10/20/50/100并跨页面保存，调整大小回第一页。

全部为当前筛选项目的累计经营口径，包含已结项和已取消项目（可用状态筛选排除）；已取消项目的合同额计 0（销售单仍保留签约事实，重新打开后恢复），已签约合同额不作为会计收入。实际成本与项目页共用批量投影，在途承诺、累计采购预算校验复用预算服务。未设预算与零预算区分；交付逾期仅统计计划日期早于今天且执行中/交付中的项目，质保阶段不再算交付逾期。待收待付按原单金额减抵减、减净收付款求余额，逾期为期限早于今天，采购应付只计已合格收货部分（未到货货款不计到期或逾期）；正向余额和负向退款分别汇总，取消项目退款仍显示。费用属于待付款，付款不重复计成本，冲销按原负向流水抵消。报表无写接口、无独立台账、无期间收入/完工利润推算。

## 公司与编号

`/api/core/company/` GET、`company/1/` 管理员 PATCH name/address/phone（需 Idempotency-Key，同一标识回放首次结果，数据不同返回 409）；`codes/`、`audit/` 管理员可读。`/api/health/` 返回 schema 版本。

`/api/core/codes/{id}/configure/` 管理员 POST，提供 Idempotency-Key，完整提交 prefix/date_format/padding/reset_cycle/reason/expected_revision。前缀为 1–10 位字母、数字、短横线或下划线；日期可为空或 YY/YYYY/YYYYMM/YYYYMMDD；普通流水补零位数 1–10，超出位数自然增长；项目采用ATM/YY/2规范时序号上限99，满额拒绝取号；周期 never/year/month/day，日期必须覆盖重置周期。生成格式为前缀＋服务器本地日期＋流水；修改配置不回退现有序号，配置保存不重置计数；后续取号遇到新的重置周期才从1起，已存在编码（含软删除）自动跳过。规则版本过期拒绝，修改原因及前后配置留审计；不允许编辑计数器、用途或历史业务编号。

## 销售

- 仅 sales_manager 角色时，只能查询、导出及操作 manager=当前用户的销售单。新增或导入只能分配给自己，已签约销售单的转交只能由管理员或该项目负责人执行，不能转给操作人本人；动作及幂等回放重新检查当前角色集合和订单负责人。签约指定具备 admin/manager 角色的项目负责人，兼任该岗位时可以承担项目经理职责。兼岗权限按平台接口所述规则合并。
- `sales/{id}/progress/` GET 复用关联项目状态、交付批次和 receivable 应收的原金额/抵减/净回款/余额（负数表示待退款）。只读且沿用销售范围，不返回项目成本、应付、银行账号或附件内容。补充协议仍由管理员/项目经理处理。
- 仅具备销售维护权限时，可读取共享客户及双用途往来单位，只能新增/编辑/导入纯 customer；兼任采购维护岗位可维护供应商。人员目录返回 roles 供销售负责人和项目负责人分别筛选，不返回工时成本。

- `sales/` GET/POST：name/customer/manager/requirements/due_date/equipment_quantity/warranty_months。总经理、管理员或销售经理创建。总经理、管理员和财务可读全部，销售经理可读本人单据，项目经理只读负责或参与项目正式关联的销售单。
- 已签约销售单的金额可见性：未签约销售单仅向具备该销售单读取权限的人员展示金额；已签约且关联项目的销售单，仅对本人负责（销售负责人）或对该项目有金额读取权的人员显示合同额、报价/原合同额、回款（交付与回款中的应收明细整体不返回）、补充协议金额与销售合同附件；其他人返回 `amounts_visible=false`，页面显示“无权查看”，合同附件 404。
- `sales/{id}/quote/` POST amount/reason/estimate_materials?/estimate_labor?/estimate_expenses?；需求中或已报价可报价。报价测算三项（非负，CNY 含税经营口径）要么都填、要么都不填（只填部分返回 400）；不填时保留上次测算，填写时记录测算人 `estimated_by`。销售单返回 estimate_materials/estimate_labor/estimate_expenses/estimate_total/estimated_margin（测算毛利率%，签约前按报价、签约后按现行合同额）/estimated_by_name，与报价金额同一可见性规则（无权时不返回）。
- `sales/{id}/edit/` POST reason、expected_updated_at 与待修改的销售基础字段；仅未签约单可改。expected_updated_at 必须等于打开表单时的版本，过时返回 409；无实际修改返回 400。修改后清除当前报价并回到需求状态，必须重新报价，原报价及修改前后内容保留在审计中。
- `sales/{id}/presale-projects/` GET 支持按项目名称、编号搜索及分页，单条读取追加项目 ID。限可签约的本人销售单或销售管理范围，只返回 id/code/name。项目须执行中、售前、无销售单、非备库且客户为空或与销售单一致。普通销售经理还须负责或参与该项目。已预关联的项目仅供对应销售单签约。
- `projects/{id}/pending-sale/` POST 提交完整 `sale_code` 与 `reason`，解除时另传 `unlink=true` 并核对原单号。项目管理范围内仅执行中、未交付的售前项目可关联已报价、未签约、未被占用的销售单。客户须匹配或项目客户为空，销售负责人须参与项目。预关联保存在项目上，不改销售单或产生应收，项目管理者可查看 `pending_sale_code`，销售单提供 `pending_project` 和 `pending_project_code`。签约前解除关联后才可终止项目、取消销售单或更换客户。
- `sales/{id}/sign/` POST date、contract_number?、presale_project?、expected_pending_project?、manager?、members?、milestones[{title,amount,due_date,trigger?,trigger_days?}]；trigger 为收款起算事件 signed/first_shipment/all_shipped/all_accepted/warranty_end（留空为固定日期），trigger_days 为事件后天数 0–365（未选事件时不得填写非零天数）。选了起算事件时 due_date 是预计日期（存入 planned_date），事件发生后到期日改为「事件日期 + 天数」并记录 triggered_on、审计 `entry.trigger`；全部发货指已发货数量达到设备数量，全部终验收与质保期满取最后一批的验收日与质保到期日。起算后不再随交付记录变化，之后由财务调整到期日。签约销售单有报价测算、且项目尚未设置预算时，测算三项带入项目首版预算（budget_revision=1，预算调整人记为测算人，审计 `project.budget` 原因「签约带入报价测算」），已有预算的历史项目不覆盖。合同编号按实际签署合同填写，去首尾空格、最多 80 字符、全局唯一（含软删除），留空为 null；签约后不可直接覆盖，历史记录不自动补造编号。节点合计必须等于最终报价。已预关联时自动沿用项目，签约页提交 expected_pending_project 复核原关联，关联失效或尝试更换项目均返回 409。未关联项目时默认新建。传 presale_project 时按项目、销售单顺序加锁，重验候选范围，禁止同时传 project_code、manager、members 或改绑。沿用原项目 ID、编号、人员和执行记录，转为销售项目，更新名称、客户、设备数量和质保，需求仅在销售单已填写时同步。保留启动日期与已有计划交期，计划交期为空时用销售交期初始化。审计 project.convert_presale 记录前后值。签约和应收在同一事务内完成，返回 id（销售）与 project。重复请求只回放，其他键再次签约拒绝。历史迁移的未签约项目保留原人员及编号。销售列表可按合同编号搜索。
- 签约及补充协议日期为已发生事实，不得晚于今天。合同收款节点可早于签约日（如已约定定金），页面提醒后保留真实日期，逾期计算仍按实际到期日执行。补充协议缺少或无法解析 expected_updated_at 返回字段级400，已有版本过时仍返回409。
- `sales/{id}/cancel/` POST reason；仅未签约单可取消。已签约合同保持历史，执行中止由项目处理，收款纠错由收付款处理。
- `sales/{id}/unsign/` POST `{reason}`（必填，最多500字，操作名 `sale.unsign`，需 Idempotency-Key）：限总经理或管理员，先锁项目再锁销售单；销售单 signed、项目 active。锁内逐条拦截（409 列出全部原因）：项目已有发货、已有补充协议、任一未作废应收已收款（净额≠0）或有未作废对账单、销售单或这些应收挂有未作废发票。通过后未作废应收 `credit_amount=amount, cancelled=true`，项目回 quoted，销售单回 quoted 且 contract_amount=0、original_contract_amount/contract_date 置空（合同编号保留，重新签约时同号不算重复）；审计写原因、原合同额/日期/编号与作废应收，通知销售负责人。重新签约走历史项目分支沿用原项目并重新生成应收。销售单序列化返回 `can_unsign`（signed、项目 active、项目范围 MANAGERS；收款等拦截在提交时判断）。
- `hr-requests/{id}/send-back/` POST `{reason}`（必填，HR_ADMINS，操作名 `hrrequest.send_back`）：approved → draft，decided_by/decided_at 记退回人，decision_note=“退回修改：原因”，清除销假结果（returned_early/actual_*/return_*）；申请起止（含销假结束）覆盖的月份考勤已锁定或薪资期间非 draft 时 409。序列化返回 `can_send_back`。
- `expense-claims/{id}/edit/` POST category/project?/task?/expense_date/amount/title/detail?（操作名 `expenseclaim.edit`）：仅申请人本人、draft/rejected；与新建同一校验，审计写 before/after，状态不变需重新提交。已审核（approved）的报销由 FINANCE 经 `reject/` 退回为 rejected（前端称“退回修改”）；序列化返回 `can_edit`、`can_send_back`。
- 报销审批范围（`services/expenses.py` 的 `visible_claims`/`can_approve_claim`）：挂项目的报销由负责或参与该项目的经理（或管理员）审批，经理列表只含本人与这些项目的报销；公司类（不挂项目）报销由人事行政、财务（或管理员）审批，经理身份看不到他人的公司类报销，审批返回 403。
- `sales/{id}/transfer/` POST：`manager`（启用的销售经理，不同于当前负责人）、`reason`（必填，最多500字），需 Idempotency-Key；仅管理员或总经理对已签约销售单操作。只改销售负责人并留审计，不改合同、金额、应收、项目及成员；原负责人随即失去本人范围访问。
- 销售独立存储报价、合同金额和签约日期；项目的同名字段为只读投影。项目执行数据在交接后独立维护。

## 项目与基础资料

项目列表 `projects/` 支持 `phase=ongoing`（需求中、已报价、执行中、交付中）、`completed`（已验收、已结项）和 `cancelled`（已取消）。省略时包含所有可见状态。BOM 入口使用 `ordering=phase` 在分页前按上述顺序分组，组内按交期升序，空交期排末尾，同交期按 ID 降序。沿用项目列表的读取范围、归档规则和公共备库过滤，进入明细仍按项目实际状态和岗位判断可用动作。

- `projects/{id}/progress/` GET 是项目流程的只读协作投影。原项目读取岗位沿用原范围；销售经理额外仅可看本人销售单关联项目的此投影，不能因此读取项目详情、采购原单或财务原单。成员移出项目、销售转交、角色撤销后即时重验；匿名拒绝。
- 进度按 `category=tasks|purchases|deliveries|entries` 分类，`state=open|all` 区分待跟进与全部记录，`page/page_size` 分页（每页最多50）。返回各类待办数量、单据节点、跟进人员姓名、业务期限、逾期标记及权限允许的原单链接，不返回金额、单价、成本、银行信息、合同内容、自由备注或审计详情。销售单原“交付与回款”仍按原权限显示应收，并通过 `progress_project` 接入此投影；仅销售观察者的收付进度只包含客户应收。
- 项目成员可查看跨岗位采购及应收/应付进度，不获得采购、收货、审批、收付款的写入权限。审批名单是当前有效岗位候选，排除申请人（创建人、最近提交人及草稿阶段改过供应商、数量或单价的人），候选人员先列具体岗位，仅凭管理员身份入选者排最后；超预算校验和管理员例外仍由原业务动作执行。预付款核准与财务处理分别展示，不能将采购经理标为合同预付款核准人。
- 任务执行人、采购创建人、安装/验收任务执行人和当前岗位候选都来自原记录，不新建可维护的流程、节点或催办表。到货待检复用隔离数量，全部已到货待检不误报未交货逾期；付款日期复用合格收货及净收付款账期计算，未起算时单列约定付款日。已取消/结项项目不显示在办逾期；管理员已移入“已删除记录”的单据不出现在默认进度中。复制跟进信息只写入用户剪贴板，不自动向他人发送消息。

- 流程进度中的款项：余额为负（含已取消）一律显示为“待退款”并计入待跟进，由财务跟进；对账/预付款草稿快照失效时显示“原业务已变化，待财务作废重建”并由财务跟进；项目已结项/取消时只对仍待跟进的行提示确认是否重开（已取消项目的退款不要求重开）；收款行使用款项名称（签约节点/售后费名称）；姓名为空或姓名/账号对应多人时，人员显示“姓名（账号：xxx）”。

- `items/`、`partners/` GET/POST/PATCH。编号自动生成；物料新建可选 code，留空自动生成，手填去首尾空格、最多 30 字符，全局唯一且包括停用/软删除；与自动取号共用锁，保存后不能编辑编码。图号加版本的唯一性只在未删除物料中判断：已软删除（未被引用的误建）物料不再占用图号，停用物料仍占用；物料新建、编辑、导入统一先锁编号规则再锁物料。物料其余字段 name/specification/unit/is_active/brand（80字符）/part_type（standard标准件、custom非标件或空）。往来单位 name/kind(customer/supplier/both)/contact/phone/address/is_active。采购员、经理、管理员维护。物料导入新增品牌/物料类别列，旧四列模板兼容；旧数据保持未分类。
- `projects/` GET/POST 支持 project_type。sales 销售项目、trade 代采购项目必填客户，research 内部研发、trial 试制项目、self_use 自用项目、presale 售前项目可留空。旧项目、旧模板及未指定类型的创建沿用 sales。列表及导出可按类型筛选，返回 requires_delivery 标明是否走交付。项目导入模板第二列为项目类型，支持中文选项。普通成员只看所属项目。
- 执行中且未关联销售单、未发货的普通项目可在编辑中注明原因更正类型。转非交付前须处理发货和现场阶段未完成任务。售前转销售须从销售签约办理。非交付项目仅生成设计、采购、装配、调试里程碑，不登记发货或售后。成本和预算按原项目归集，销售毛利率只统计有有效合同额的项目。
- `projects/` 列表与详情另返回只读统计 task_total/task_done/task_overdue（不含已取消、已删除任务；task_overdue 为未完成且计划日期已过的任务数）、`member_names`（成员姓名，同名规则同负责人）和 `has_sale`（是否有销售单，区分“无合同”与“已建销售单未签约”）。列表支持 `ordering=-id|due_date|-due_date|-task_overdue|phase`（交期为空排最后，其他值 400）和 `overdue=true|false`（有逾期任务，或执行中/交付中且计划交期已过）。`projects/{id}/readiness/` GET（项目经理范围）只读返回发货、验收、结项前的逐项检查（key/ok/label/detail/blocking/target），与对应动作共用同一组校验，应收状态项（key=receivable）仅提示不拦截且只对金额可读人员返回，detail 逐个列出未收节点（款项名、未收金额、到期日、是否已逾期）；`projects/{id}/attention/` GET（项目执行参与范围）只读聚合项目待办摘要计数（tasks/shortage/acceptance，以及按采购可读/可批权限分别附加 drafts/receipts/partial 与 approvals，口径与各列表及 BOM 缺口一致）；`projects/{id}/finance-summary/` GET（金额可读角色）返回应收、应付、费用各自的应结、已结、未结、逾期与待退款。交付批次另返回只读 stage（installing/awaiting_acceptance/accepted）、installer_name、acceptor_name。
- `edit/`：reason 和待修改项目字段；签约或已有交付后不能直接改客户、设备数量、质保约定，包括无销售合同的独立项目；移除成员及更换负责人不能遗留待办，原负责人仍有任务时须先改派或保留为成员。关联未签约销售的历史项目修改需求后回到需求状态并清除当前报价，原报价保留审计。
- `cancel/`、`reopen/`、`close/`：reason。取消需要处理采购、退料和应付，原合同历史保留；结项要求任务和采购办结、余额归零、报销及对账和银行核对完成。销售项目还须全部设备验收，重开回到已验收。其他项目可从执行中填写结论直接结项，重开回到执行中。关联未签约销售的历史项目重开恢复需求或已报价状态，不能直接进入执行中；直接创建的执行项目沿用原规则。
- `cost/` GET：materials（领料、退料与换版后的旧版报废、送修出库）、labor、expenses、purchase_return_variance、total。仅管理员、经理、财务可看。
- `cost-analysis/` GET：预算、实际、已承诺（在途）、实际＋在途、预算余量，以及累计采购净额和超额提示；仅管理员、经理、财务可看。另返回 `quote_estimate`（签约销售单有报价测算时：rows[{key,label,estimate,actual}]、total、actual_total、margin；否则 null），只作报价准确度对照，不参与预算占用与超预算判断；经营报表行另返回 `estimated_cost`。材料实际含采购退货价差；在途仅为已批准未收货采购，按累计收货分角规则计算。人工、费用没有承诺计划，列为零，不代表完工预测；未付款费用已经计入实际，不重复计入承诺。
- `budget/` POST materials/labor/expenses/reason/expected_revision：管理员、经理在执行中/交付中/已验收项目设置或更正预算。三个金额非负，0 为零额度；版本必须等于查询时的 budget_revision，否则 409。旧项目默认为未设置预算（null），不启用拦截，不能用 0 代替未设置；设置后不支持清空，所有更正留审计。

## BOM 与采购

- 采购明细、询价、供应商协议价按最多 6 位小数保存，最多 16 位整数。改价、返修、让步接收及导入沿用同一精度。期初与现有库存登记的单位成本也可输入 6 位。明细用原单价乘数量后按 ROUND_HALF_UP 舍入到分，逐行汇总。分次收货用累计金额差，资金与库存金额仍为两位小数。
- 仓管在已批准、部分收货或已收货的采购单上 POST `purchases/{id}/request-reversal/`，提交 `reason` 与 `kind`。`receipt` 须带非空的 `receipts` 原收货流水 ID 列表，`order` 指整单，不选流水。每单最多一条未决申请。只记录申请，不提前冲回。
- 采购列表及详情返回 `reversal_request`，含申请编号、类型、收货范围、申请人、时间、原因及 `can_review`。`pending_reversal=true` 只列待反审单。工作台 `approvals` 在分页前按可办理范围筛选，将反审排在普通审批前。`reversal_count` 是当前账号可办理的反审总数，与分页无关。审批人驳回调用 `reject-reversal/`，同意时按申请类型走原 `reverse-receipts/` 或 `unapprove/`。均须带 `request_id` 及原因，锁内核对申请编号、人员分离、收货范围及原业务条件。以审计时间线追踪申请与结论，保留采购原状态流转。

- `projects/{id}/demand/` GET：revision、lines[{bom_line,item,item_code,item_name,specification,brand,part_type,assembly_unit,unit,is_active,quantity,issued,incoming,available,shortage,last_received_date}]（缺料行另有 cancelled_order{quantity,reason,text}：本项目最近一次取消采购且之后没有再下单的说明，不含采购单号，否则 null；last_received_date 为本项目该物料最近一次未冲回采购收货的入库日期，无则 null；BOM 采购缺料导出同列“本项目最近入库”）。品牌/类别读取物料事实，单元读取项目 BOM 行，计算可用库存时扣除其他执行中、交付中项目已到货且仍需领用的数量。关联采购的已收数量（扣除退货）先计入原BOM行（已领部分计入已领，在库部分计入可用）；关联采购优先计入原BOM行在途，其余在途、已领和共享库存按行顺序分摊一次；单行采购上限为用量减本行关联在途，再减已归属本行的已收；展示分摊不代表单元实际领料归属或保证可领。
- `revise-bom/`：必填 expected_revision、lines[{item,quantity,change_note,assembly_unit?}]，单元为100字符内的设备功能单元名称，显式空值可清空，省略保留旧值。版本取自 demand 或导入预览，缺失/格式错误返回 400，过时返回 409；数量不小于已领与在途，已有行修改需说明；同一物料在同一单元只有一条有效 BOM，同物料允许跨单元；不增加多层BOM或独立单元表。修订可带行id以更改单元，替换物料需新增行。总量不得低于物料已领与在途（与BOM导入预览共用同一总量校验，只核对本次数量变化或新增的物料；提示带物料编码、名称与最低可改数量），单行数量不得低于其关联未收采购。
- `bom/{id}/remove/`：reason，仅无该行未收采购且其他单元总量足以覆盖物料已领与在途时可移除，保留软删除历史。
- `bom/{id}/replace/` POST item/quantity/change_note/required_date?/application_date?/applicant?：替换物料（升版或换型），同一事务内在原单元新增新物料行并软删除原行，审计写 `bom.remove` 与 `bom.revise`（detail 带 `revision_change`、`converted`）；按下文“非标件换版”处理：旧版在途转新版、已领和已到货多出的转“旧版待处理”，不再因关联在途或已领用拦截。新物料须与原物料不同、在用，且目标单元不得已有该物料；旧版在途转为新版后新版各单元合计须覆盖新版已领、在途与转来数量，否则 409 并给出新版最低数量。返回 id/removed/change/converted。`bom/remove-batch/` POST project/ids/reason：一次事务移除 1～500 行，任一行被拦截则整批不动，提示逐行列出物料编码、数量与采购单号。停用物料不能通过 `revise-bom/`、导入或替换新增/修改到 BOM，报错写明物料编码和名称，并提示用“替换物料”换成在用物料或移除该行。`bom/changes/?project=` GET 项目成员可读的 BOM 变更记录（分页）。
- 物料购买链接（迁移 `business.0030_item_purchase_url`）：`Item.purchase_url`，最多1000字符，可空，不参与查重和物料身份，已引用或已按类别编码的物料也可修改或清空。`items/` 新增、PATCH 时只接受含 http(s) 链接的文本：保存其中第一个 http(s) 链接（淘宝、京东 App 的分享文字只留链接，去掉结尾标点），找不到链接或超长为字段错误 `purchase_url`。物料列表与详情、`bom/`、`projects/{id}/demand/` 每行、采购明细 `lines[]` 返回只读 `purchase_url`；物料导出、BOM 三种导出带“购买链接”列。物料导入模板末列“购买链接”（旧模板照常接受）。BOM 导入末列“购买链接”：新建物料按文件保存；已有物料原来没有链接时补填（`material_hint` 写“已补填购买链接。”，只补链接、用量不变的文件也可导入），已有不同链接不覆盖并提示；链接无效时只提示不保存，不算行错误。前端只把 http(s) 链接渲染成新标签页打开的链接（`rel="noopener noreferrer"`），文字按网店域名写淘宝、天猫、京东、1688、拼多多，认不出的写“购买链接”。
- 非标件换版（迁移 `business.0029_revision_change`）：同一物料一个图档版本一个编码不变，换版＝原单元换成新物料并留 `RevisionChange`（不可改记录：project、old/new item、old/new line、单元、新旧数量、转换的在途数量、原因）。替换物料、升版和导入“替换原编码”共用同一换版逻辑：
  - 在途：关联原 BOM 行、未作废、未收完的采购明细，未到货余量（数量−已收−已取消−隔离待检）转为新版。草稿、待审批的直接把该明细改成新物料与新 BOM 行（`revision_role=converted`）；已批准、部分收货的取消旧版余量（应付按累计舍入差冲减），同单新增新版明细（原单价、原明细交期，`revision_pending=true`），应付金额增加新版明细金额。审计写 `purchase.revision_convert`。待审批单有待处理修改申请时 409。只转关联原行的采购，未关联 BOM 的共享在途不转。
  - `purchases/{id}/revision-review/` POST line/decision(confirm|cancel)/unit_price?/confirm_over_budget?/reason（返回 id 与 `contract_version`：本单最近归档的合同版本号，无归档为 null），采购岗位：confirm 按新图改单，可改单价（应付按未取消数量同步调整，调后应付不得小于已冲减金额；调高单价须采购审批岗位、申请人不能确认本人单据（管理员例外须原因），调价超预算须 `confirm_over_budget=true` 且预算调整人不能确认，管理员例外）；cancel 取消该新版明细余量（同 `cancel-remainder/`）。`revision_pending` 的明细收货（含隔离）返回 409。采购明细返回 `revision_role`、`revision_pending`、`revision_from`、`revision_from_name`。
  - 旧版待处理按项目实时计算、不另记余额：已领用超出现 BOM 需求的为“已装机”，到货未领（收货与采购退货扣除已领、报废和送修出库）超出剩余需求的为“在库”；在库再扣除留作备件与未收货的在库返修，已装机再扣除已登记报废与未作废的已装机返修。`projects/{id}/obsolete-parts/` GET（仓管、BOM 维护岗位、采购岗位，按项目范围）返回 parts（每个旧物料一行：change、新旧编码与版本、单元、pending_stock、pending_issued、各处理数量、open）与 changes（换版记录，不含金额）。`demand/` 另返回 `revision_changes`（本项目换版记录数）。
  - `revision-changes/{id}/dispose/` POST source(stock|issued)/kind(scrap|keep)/quantity/reason：在库的报废或留作备件只由仓管登记，报废按库位顺序出库（StockMove `kind=scrap`，挂项目、计入项目材料成本），留作备件只登记不出库；已装机的只能报废，仓管或 BOM 维护岗位登记，只记数量不动库存。数量不得超过对应待处理。写不可改的 `RevisionDisposition` 与审计 `revision.dispose`。
  - `revision-changes/{id}/rework/` POST source/quantity/supplier/unit_price/due_date/note?，采购岗位：生成一张返修采购草稿（新版物料、挂换版链上仍在用的新版 BOM 行、`revision_role=rework_stock|rework_issued`），数量不得超过待处理与新版剩余需求；之后照常提交、审批、收货。在库返修的明细收货时同数量旧版按库位顺序出库（StockMove `kind=rework`，计入项目材料成本），库存不足则整笔收货 409。
  - `bom/{id}/upgrade/` POST drawing_revision/change_note/quantity?/name?/specification?/required_date?/application_date?/applicant?/projects?[]：仅带图号的物料。新版本号不得与原版本相同（忽略大小写与空白）；同图号、同版本的在用物料已存在则复用，否则复制原物料（类别、品牌、物料类别、单位，名称与规格可改）经基础资料新建并自动编号。`projects` 为同一物料仍在 BOM 中的其他项目（`bom/{id}/upgrade-scope/` GET 列出并标注 `writable`），对每个项目的该物料所有单元按原数量换版，需对该项目有 BOM 维护权限；默认只改本项目。返回 id/change/item/item_code/created_item/converted/projects。`upgrade-scope/` 每个项目另返回 `in_transit`（该项目该物料关联 BOM 的未到货在途）与 `issued`（已领用），数量按三位小数格式化。
  - 版本链：同图号（忽略大小写与首尾空白）的换版记录把旧版指向新版，换成不同图号的物料不算旧版过时；同一旧版在多个项目换版时取最近一次；改回旧版形成环时以环里最近一次换版的新版为准；链上最新版本停用时退回最近的在用版本。`items/` 列表、详情、`similar/` 返回 `newer_revision`（{id,code,name,drawing_revision}，无更新版本为 null），导出、删除快照不含该字段；`projects/{id}/demand/` 每行同样返回 `newer_revision`。`items/{id}/revisions/` GET（可读物料的岗位）返回 drawing_number、versions（同图号全部物料：id/code/name/specification/drawing_revision/is_active/superseded_by/latest）与 changes（仅项目参与岗位，按可见项目过滤，最近 200 条：时间、操作人、项目、单元、新旧编码与版本、新旧数量、改单数量、原因）；无图号返回空列表。
  - `bom/{id}/revision-impact/` GET（本项目 BOM 维护岗位）：换版前预估，返回 line/item_code/in_transit（关联本行的未到货采购：purchase/code/status/status_label/quantity/pending/blocked，blocked 表示待审批单有待处理修改申请会被 409）与移除本行后的 issued/received_unissued/need_after/pending_issued/pending_stock，口径同“旧版待处理”。
  - BOM 导入末列“替换原编码”：填写本项目该单元原物料编码，`bom_action=replace`（返回 replaces/replaces_line/replaces_name/replaces_revision，before_quantity 为原行数量），变更说明必填；原物料不在本单元、同一原行被多行换版、同时修改被换版的原行、目标单元已有新物料均为行错误；旧版在途转新版后新版合计不足同样为行错误。编码留空且原物料有图号、本行未写其他图号时按升版处理（只需填新的图档版本，名称、规格可改，其余沿用原物料），material_action 为“升版新建物料”或“复用已有新版物料”。新增或修改的行物料已有更新版本时返回 `newer_revision` 与提示 `revision_hint`（不拦截，仍可按旧版导入）；换版行返回 `replace_impact`（in_transit 与按导入后数量预估的旧版待处理，同 `revision-impact/`）。确认时先按 revise-bom 保存其他行，再逐行换版；`summary` 增加 `replace`。
- `projects/bom-template/` 返回18列模板（见上文“产品编码与 BOM 申请信息”，“替换原编码”见“非标件换版”，“购买链接”见“物料购买链接”，末列“备注”写入BOM行remark：非空且有变化才更新并审计bom.remark，空值保留原值，不触发变更说明要求），兼容旧三/四/七列及15、16、17列模板（旧三列保留原单元，15列按不换版处理，15、16列都按无链接处理）；`projects/{id}/import-preview/` multipart 单个 file（CSV/XLSX，5MB、1000 行上限）。返回 expected_revision/lines/errors/can_import。新16列（及15列）模板经 `bom-import-confirm/` 提交token确认；旧模板确认时仅将 bom_action 不是 unchanged、merged 的行的 item/quantity/change_note/assembly_unit 提交 revise-bom；禁止直接提交预览中的行号或展示字段。
- 采购列表及项目BOM共用左右同屏的选料与采购草稿界面，窄屏上下排列。品牌/单元/类别/产品编码类别同一维度多值为或，维度之间为且；跨页及筛选变更保留勾选、数量、价格与明细交期，切换项目清空草稿。无缺口或停用物料不能选择；刷新后失效行保留提示，须调整或主动移除，不能静默丢弃输入。明细按稳定 bom_line 关联，不按物料合并或按数组下标回填。数量三位小数、含税单价最多六位小数，前端逐行四舍五入到分后合计，仅作为预览，不提交派生金额。通过原 purchases/ 的 from_demand/bom_line 和幂等键保存，服务端在锁内重新校验缺口、状态和金额；不能超额或重复占用缺口，订单仍为单供应商草稿，提交审批流程不变。
- `purchases/` POST：project/supplier/due_date/note/lines[{item,bom_line?,quantity,unit_price,due_date?}]/from_demand。按缺料采购必须关联 BOM 并在服务端重新检查缺口。
- 手工采购超出 BOM：`purchases/` POST 与草稿 `edit/` 的未关联 `bom_line` 明细，数量超过本项目该物料缺口（BOM 需求、已领、本项目已到货未领与在途后的还可采购量，共享库存不计）时，须在请求中填写 `over_bom_reason`（选填字段，超出时必填），否则返回 400 并列出各物料的需求、已领、已到货、在途、还可采购量；填写后审计 `purchase.create`/`purchase.edit` 保存 `over_bom` 与原因。不在本项目 BOM 内的物料不拦截，仅在审批复核中提示。`from_demand` 与关联 `bom_line` 的行仍按原缺口、行用量校验。采购导入模板末列为“超 BOM 采购原因”（`over_bom_reason`，整单一个原因：同一分组号任一行填写即可，留空行不算单据信息不一致，各行不同原因去重后以“；”合并，合计最多500字符），按同一校验传给 `purchases/`：组内明细超出缺口且未填写时预览/确认逐行报错并定位到该列；不含此列的上一版模板仍可导入。
- `purchases/{id}/submit/`、`approve/`：空对象。采购员提交，经理批准，批准生成唯一应付。申请人集合为创建人、最近一次提交人及草稿阶段改过供应商、数量或单价的人；申请人不能批准本单，管理员须填写例外原因。本单首次提交后调整过本项目预算、且按调整前预算本单会超预算的人，不能普通批准本单（管理员例外须填原因）；超预算批准流程不变。`approve/` 的 `reason` 选填（缺省“批准采购”）。
- 采购明细 `cost_reason`（空=未归类、normal 采购物料、design 设计更改、customer 客户更改、loss 生产丢失/损坏）是材料成本拆分的唯一依据；`cost-analysis/` 的 `materials_split` 为投影，各部分相加恒等于材料一行，不影响预算校验。`projects/{id}/cost-reasons/` GET 返回待确认建议或指定 `purchase` 的明细（不含单价），POST `lines[id,before,cost_reason]` 改归类，限采购岗位及可访问项目的项目经理，审计 `purchase.cost_reason`；不改变数量、金额、收货、应付。
- `purchases/{id}/budget-check/` GET：经理、管理员、财务读取待批准采购的批准后预算对比与 snapshot。`approve/` 在项目锁内重新核算；任一类别、总计实际＋在途超过预算，或累计采购净额超过材料预算，返回 409，不产生应付或防重复凭据。响应另附只读 BOM 复核（不进入 snapshot，不改变预算拦截口径）：`bom_warnings`（本单未关联 BOM 行的明细超出本项目 BOM 缺口或不在本项目 BOM 内的逐条提示）、`bom_lines`（明细 id 到提示的映射）、`over_bom_reason`（创建/修改时填写的超 BOM 采购原因，取自审计）；批准审计同时保存 `bom_check`。收货不释放累计采购额度，取消余量、供应商退货按应付冲减释放额度。
- 待审批采购提供 `request-change/` POST `{reason}`，沿用采购维护岗位与项目范围。申请只记录修改原因，不改变数量、单价、库存或应付；同一单只允许一条待处理申请。`review-change/` POST `{request_id,decision:approve|reject,reason}` 由有范围的采购审批人处理：同意退回草稿，修改后重新提交审批；驳回保留待审批和原内容。审批分离覆盖原创建人、最近提交人、数量/单价修改人及当前修改申请人，兼任角色不能自批；管理员例外须说明原因并留审计。旧 `reject/` 退回也执行人员分离，有待处理申请时必须先处理申请，不能通过旧接口绕过。
- `change_request` 只读返回当前待处理申请的编号、申请人、时间和原因；`can_review_change` 表示是否允许当前人员处理。待处理期间普通批准、超预算批准、直接退回均拒绝；待处理期间待审批单直接作废也拒绝；无待处理申请时采购维护人员可填写原因整单作废。待审批单删除（含管理员批量删除）仍拒绝。已批准、部分/全部收货的单据不支持此申请，继续用原取消余量、更正流程。原单退回草稿后可更换为在用供应商，保留原单号和账期，可同时调整单价和账期。处理记录保留更换前后的供应商。已有应付记录的单据保留原供应商归属。物料选错可作废后重建。
- 修改申请与处理结果复用原不可删除审计记录，不新增审批表或可配置工作流；在项目锁、采购单锁和原幂等凭据内执行，旧申请编号不能处理新申请。列表、工作台和项目进度显示“修改申请待处理”，处理记录保留双方原因及同意/驳回结果；待办排除原申请人和当前修改申请人。
- `purchases/{id}/approve-over-budget/` POST reason/confirmed/expected_snapshot：经理或管理员明确批准超额，confirmed 必须为 true，reason 必填，snapshot 必须等于锁内实时核算结果，否则 409 要求重新查看。保存批准人、原因及完整预算检查快照，不自动增加项目预算；管理员调整预算后自己批准超额时，审计与普通批准一样标记 `budget_adjuster_approval`。预算设置和超额批准沿用经理角色，但最近预算调整人不能自行批准超额采购（403）；其他经理复核，管理员例外也必须填原因。不增加独立审批角色或多级流程；审计保留两类动作。
- `receive/`：location/reason?/received_date?/backfill_reason?/lines[{line,quantity,pending_quantity?,remark?}]，line 是本单采购明细 id；quantity是合格入库数量，pending_quantity是隔离待处理数量（默认0）。说明 `reason` 选填（可写送货单号，缺省“采购收货”）；补录原因 `backfill_reason` 仍按日期规则必填。本次未到货行允许两者均为0并跳过，整批至少一行有正数量且每行不超过实际未到数量；重复明细仍拒绝。实际日期早于采购创建日时必须填写补录原因，并继续遵守锁账限制，包括全部隔离的到货。采购返回只读 created_at 供页面判断是否提示补录原因。隔离不计可用库存、不减少承诺或应付；仓管分批合格入库，累计金额保留分角差。采购页面根据原明细的合格/隔离数量显示“已到货待检”及隔离数量，不增加独立状态事实。
- `receive/` 另接受明细 `cancel_remainder`（布尔，余量不再到货）与整单 `cancel_reason`：勾选的行在本次收货后把剩余未收数量（采购数 − 已收 − 已取消，含本次）一并取消，本次数量可为 0（只取消不收货）；有勾选时原因必填，无勾选时传原因拒绝。取消与收货在同一操作、同一事务和同一防重复凭据中完成，任一校验失败整单不收货也不取消；取消沿用 `cancel-remainder/` 的规则（采购权限及项目范围、隔离未清拒绝、应付按累计舍入差额冲减并写取消审计），纯仓库岗位勾选返回 403。本次已收足的行没有余量可取消返回 400。响应在有取消时附 `cancelled[{line,quantity}]`。页面收货表格逐行勾选“到货”（默认全选并按待收填入，取消勾选的行数量清零且不提交），入库日期放在第一项；多送（合格＋隔离超过待收）在提交前逐行提示，引导采购“新建采购”补单；仅采购/管理员看到“余量 X 不再到货”及原因。
- `cancel-remainder/`：reason、可选 lines[{line,quantity?}]。已批准采购支持按明细、按数量取消；quantity 省略时取消所选明细全部未收余量，未选明细保留。所选明细有隔离数量时先处理隔离品。草稿和待审批采购允许整单作废（原因必填、不接受 lines，待审批单尚无应付）；待审批单有待处理修改申请时拒绝作废，须先由审批人处理申请。不传 lines 整单取消。采购页面对已批准、部分收货单提供“整单取消未收余量”，只填一次原因；原按明细取消与整单取消弹窗可相互切换。整单取消范围由服务端锁内计算，任何剩余明细仍有待检数量则整单拒绝，不跳过；已收货、库存和付款流水保留。应付仅按本次取消数量的累计舍入差额冲减，已付多出部分形成待退款余额；审计保留明细与原因，重复请求不再次冲减。

## 库存与纠错

- `stocks/` GET（另支持 `id__in=1,2,3` 一次读取指定库存行，供勾选批量领料重读当前数量），另返回只读 `last_received_date`（该库位最近一次采购合格入库日期，取流水 received_date，历史流水无日期时按登记当天；无采购入库为 null），列表显示在“库存数量”下方（“入库 日期”），导出列为“最近入库日期”；`stocks/opening/` 管理员 POST item/location/quantity/unit_cost/reason?（选填，缺省“期初库存”），只允许无历史库位；`stocks/register/` 管理员、仓管、采购经理 POST bom_line/location/new_location?/quantity/unit_cost/reason，从 BOM 行登记库房已有、系统未录的实物：先锁项目再锁物料，库位无历史记 opening、有历史记 count，流水不归属项目、不算项目到货，返回 `shortage`（该行登记后的缺料）与 `other_projects`（还有几个在执行项目待领同一物料，库存不预留），审计 `stock.register`；停用物料和已验收、结项、取消的项目拒绝。`bom/{id}/remark/` POST remark（≤500，空串清除）：BOM 维护、采购与仓库权限改写 `BOMLine.remark`，不更新 `updated_at`，因此不改变 BOM 版本哈希，审计 `bom.remark`；`demand/`、BOM 列表与导出（末列“备注”）返回该值，物料跟踪 `notes` 合并备注与变更说明。
- 领料单 `IssueSlip`（表 `lean_issue_slip`，迁移 `business.0027_issue_slip`）：每次领料提交生成一张，单号走编号规则 `issue_slip`（缺省前缀 `LL`，由 `init_system` 建立，安装、升级和容器启动时都会执行），单头为 project/task?/reason/recipient（领料人：实际来领料的人，可不是系统用户，选填、最长 80 字，迁移 `business.0032_issueslip_recipient`，历史单为空），经办仓管与时间取 created_by/created_at；`issue-slips/` 列表与详情返回 recipient，搜索覆盖 recipient，`moves/` 每行返回所属领料单的 recipient；明细即其下的领料流水（`StockMove.slip`，历史领料与其他流水为空）。领料单与流水同为不可覆盖、不可删除的记录；退料仍按原领料流水登记，不改领料单。表格导入领料（`moves` 导入）逐行沿用单行领料，每行各生成一张领料单。
- `stocks/issue/`：project/stock/task?/quantity/reason/remark?/recipient?；生产领料受 BOM 上限约束，已验收项目必须关联未完成的售后任务。`reason` 选填（缺省“项目领料”，售后任务为“售后领料”）。生成一张单行领料单，返回 id（流水）/slip/slip_code/moves/count。
- 出入库业务日期：`stocks/opening/`、`stocks/register/`、`stocks/issue/`、`stocks/bom-issue/`、`stocks/return-batch/`、`stocks/transfer/`、`stocks/outsource-issue/`、`stocks/outsource-return/`、`moves/{id}/return-material/`、`moves/{id}/return-purchase/` 接受可选 `date`（YYYY-MM-DD，不晚于今天；退料、采购退货不早于原流水日期；落在锁账期间返回 409），存入 `StockMove.received_date`，缺省为空即按登记当天。`moves/` 返回 `business_date`，`received_date` 仅采购收货有值；`issue-slips/` 返回 `issued_on`；两者的 `date_from`/`date_to` 都按业务日期筛选。反审、红冲判定按业务日期，冲回流水记在办理当天。期初、领料导入模板末列为可选日期。成本按录入时的加权平均价，不倒推。
- `stocks/bom-issue/` 批量领料（仓库岗位，项目范围），按 BOM 领料与库存页勾选批量领料共用：GET `?project=` 列出本项目 BOM 仍有未领需求且有库存的物料，按库位逐行返回 stock/物料信息（含 part_type、product_category，前端据此筛非标件/标准件）/required_quantity/issued_quantity/bom_remaining/available 及建议 quantity（前端行默认不勾、数量为 0，勾选后填入建议数量，只提交勾选且数量大于 0 的行；同物料多库位按库位顺序依次填满还可领量），并返回 pending_items、missing_items（缺库存物料数）。POST project/lines[{stock,quantity,remark?}]/task?/reason?/recipient?/confirm_shared?（操作名 `stock.issue_batch`，需 Idempotency-Key）：同一库存行不得重复，逐行沿用单行领料的 BOM 剩余、库存与共享到货校验，错误提示带物料名（库存不足另带库位与当前可用量），任一行不通过整单不出库、不生成领料单也不占用单号。不带 task 时项目须执行中或交付中（已验收项目返回 409 并提示改用勾选领料选售后任务）；带 task 时与单行领料相同：须为本项目未完成任务，已验收项目只能是售后任务（否则 400），售后任务领料不占 BOM 剩余，`reason` 缺省“售后领料”。整批生成一张领料单，返回 slip/slip_code/moves/count。
- 批量领料涉及其他项目到货且未确认挪用时，返回 409 和 `shared_conflicts[{stock,requested,overlap,projects:[{project,quantity}]}]`。overlap 是该库位本行会占用的数量，projects 列出涉及项目及其已到货待领总量。同料多库位累计核对。界面按库存行标识标红置顶，保留原始行号，支持逐行或一次取消全部占用行。再次提交仅出库仍勾选的行，缺料由项目 BOM 按实际已领、可用和在途数量计算。
- 物料跟踪 `material-tracking/` GET（OPERATION_ROLES，项目范围同 BOM；`services/material_tracking.py`，只读）：分页 `{count,results}`，每个「项目×物料」一行，行来源为项目 BOM 行、本项目未作废且未全部取消的采购明细、本项目非售后任务的领料流水三者之并（后两者不在当前 BOM 的标 `in_bom=false`：quantity 为 null、shortage 为 0）。参数：project（指定项目；缺省只含 draft/quoted/active/delivering，`all_projects=true` 含全部）、search（物料编码/名称/规格/图号/品牌、项目编号/名称，空格分词）、part_type、status（shortage/incoming/unapproved/ready/issued，非法 400）、supplier（该行有此供应商的未作废采购）、outside_bom=true。行字段：项目与物料资料、assembly_units/required_date（最早）/application_date（最早）/applicants/notes（BOM 变更说明），quantity（BOM 合计），shortage（各 BOM 行按 `bom.allocations` 同一口径求和），ordered（已批准、扣取消）、unapproved（draft/submitted）、incoming（已批准未收未取消）、received（已收扣采购退货）、last_received_date（`live_receipts`），issued（领料减退料，不含售后任务）、last_issued_date、issue_slips/slip_refs[{id,code}]、recipients、issue_notes（非缺省领料说明），due_dates（明细交期或单头交期去重排序）、status/status_label（BOM 内：已领≥需求→issued，缺料>0→shortage，在途>0→incoming，待批>0→unapproved，否则 ready；BOM 外：在途→incoming，待批→unapproved，已收>已领→ready，否则 issued）。采购单号 purchase_codes/purchase_refs[{id,code,status_label}]、suppliers、buyers（采购单创建人）、delivery_notes（非缺省收货说明，即送货单号 / 备注）仅对 PURCHASE_READERS 在其项目范围内的行返回；unit_prices（去重，前端多个时显示“多个”）、amount（净数量×单价合计）仅对 MONEY_READERS∪PURCHASERS 在其项目范围内的行返回（逐行按项目判断：经理兼仓管时，仓管岗位能看到其他项目的行和数量，单价金额仍只限经理负责或参与的项目）。排序：项目编号倒序、物料编码。数量合计按分组一次读取，查询数与行数无关。`material-tracking/export/` GET `file_format=csv|xlsx`（导出限流，上限同其他导出）按同一筛选导出全部行，列按同一岗位规则取舍（任一行可见即保留表头，不可见的行留空），含“是否在 BOM”。前端路由 `/tracking`（导航“物料跟踪”，与 BOM 同岗位），手机为卡片。
- `issue-slips/` 只读（读取岗位与项目范围同 `moves/`）：列表返回 code/project/project_code/project_name/task/task_title/reason/line_count/items_summary/created_at/created_by/created_by_name，支持 `project`、`task`、`date_from`/`date_to`（领料日期）筛选和单号、项目编号名称、物料编码名称搜索，可导出；详情另返回 company_name（打印抬头）与 lines[{id,stock,item,item_code,item_name,specification,brand,drawing_number,drawing_revision,unit,location,quantity(正数),remark}]，不含成本金额。
- `stocks/{id}/count/`：quantity/expected_quantity/expected_updated_at/reason，拒绝过时盘点快照；只有零库存盘盈可由管理员额外给 unit_cost。
- `moves/` GET；`moves/{id}/return-material/`：quantity/reason，不能超原领料或退回已交付部分的必要材料。
- `moves/` 与 `payments/` 列表可追到来源单据：库存流水另返回 item_code/unit/project_code/project_name/purchase/purchase_code/slip/slip_code/created_by_name，可按 `slip` 筛选，页面“业务日期”列取 business_date（没有填写日期的按登记当天）；收付款流水另返回 kind/project_code/project_name/partner_name/purchase/reconciliation_code，对账单显示编号而不是内部 ID。`entries/` 另返回 purchase_code，列表按“未结在前、到期日先后、编号”排序。
- `moves/{id}/undo-return-purchase/` POST reason（必填），仓库岗位：追加一条方向相反的 purchase_return 流水（`undoes` 指向原退货），按原金额恢复库存、已退数量和应付冲减；重复撤销、退货后有未作废结算单、补发已收货、质保退货返回 409。
- `return-purchase/`：quantity/reason，供应商冲减按原采购成本，库存按移动平均价值退出，价差单列。采购退货与领料一样，会占用其他项目已到货未领用物料时须勾选 `confirm_shared` 确认并留审计。

### 收货与项目出库操作明细

- 收货和项目领料页面展示项目号、产品编号、零件名称、图号/型号、版本/品牌、单位、需求数量、零件类型及末列备注；收货保留BOM单元，区分待收、本次合格和隔离数量。图号与型号、版本与品牌分别标明来源；数据直接取原物料资料，不允许在收货/领料时改物料资料。电脑为可横向滚动表格，手机逐项展示，20行分页且翻页保留输入。收货逐行勾选本次到货，表头可全选，摘要显示入库日期、已勾选行数和本次合格/待收合计。
- `purchases/{id}/` 明细（仅单条读取）另返回 `receipts[{id,received_date,quantity,location}]`（该明细逐批合格入库流水，按日期排序）和 `last_received_date`；列表接口不返回，避免列表逐行展开流水。查看明细首列合并名称、编码、规格（及图号、品牌），项目号与单元同列，另列待收与入库日期（分批时列出最近 3 批），表头显示最近入库日期；手机按行卡片显示，短值两栏并排。
- 收货需求数量取关联BOM单元数量；无BOM采购取本单明细数量。领料需求随所选项目读取并汇总同物料BOM数量，售后按任务领用；库存仍是公司共享库存，不建立虚构的单元库存。
- 逐条备注 `remark` 选填、最多500字符。合格收货和领料写入原不可覆盖库存流水的备注字段，分批记录互不覆盖；仅隔离到货的备注保留在原采购处理审计中。库存流水列表末列显示备注，采购处理记录提供到货备注。历史流水默认空备注，数量、金额及原原因不变；本次不改导出/打印布局。
- 采购明细只读补充图号、版本、型号、品牌、编码类别、单位和BOM需求，采购头补充项目编号；库存只读补充图号、版本及编码类别。仓管继续无权读取采购单价和库存成本，服务端仍在锁内校验权限、项目状态、数量和重复提交。

## 任务、交付、售后

- `tasks/` POST：project/kind(design/purchase/assembly/test/shipping/site)/milestone?/title?/description/assignees/due_date（兼容单人assignee）。六阶段分别为设计、采购、装配、调试、发货、客户终验收；旧 design/assembly/test 数据原样保留，安装/验收/售后仍沿用原 kind 和业务关联。milestone 为固定20节点代码，可空；非空时须与阶段匹配，同项目同节点在未软删除任务中唯一。title 留空时使用节点标题，自定义任务须填 title。项目经理创建六阶段任务；生产经理仍仅在参与项目创建assembly/test，新增采购/发货/site不扩权。批量导入末列增加选填“里程碑节点”，兼容原六列表头；阶段和节点提供中文下拉。预览、确认及凭据重放均重新授权。
- `tasks/milestone-template/?project={id}` GET 返回六阶段、20节点、自动汇总标记、已存在节点及生成权限；`milestone-summary/?project={id}` GET 返回阶段计划数、完成数和逾期数，不包含金额。阶段计划不计已取消节点及实际交付自动生成的批次安装/验收任务，批次任务仍在原列表执行。任务列表phase参数按六阶段筛选，site同时包含install/acceptance，方便直接处理批次安装；原kind筛选不变。`milestone-summary` 另返回尚未生成的节点数 `missing`，客户终验收阶段的计数包含各批安装/验收任务，发货阶段在已有交付时返回 shipped/equipment；`projects/{id}/progress/` 各分类另返回待跟进且已过期限的条数 `overdue`。
- `tasks/apply-milestones/` POST project/lines[{kind,milestone?,title?,description?,assignees,due_date?}]（兼容单人assignee）；项目经理/管理员在执行中或交付中项目生成1～100项计划，项目加锁、ActionReceipt幂等、整批校验与回滚。固定模板20节点，可移除不需要节点或追加自定义任务；同项目已有节点（含已取消）跳过，不覆盖负责人、日期或状态。旧任务不自动匹配或改写。复用Task，无独立可配置流程或里程碑台账。
- 任务支持多人共同执行：创建、模板生成、重新分配与重开接受 `assignees: [人员ID,...]`，至少一名、不得重复、均须已启用且有项目访问权限。兼容原单人 `assignee`，两种输入不得同时传入。响应保留首位 `assignee`，增加完整 `assignees`，`assignee_name` 展示全部姓名。我的任务筛选、工作台及进度人员展示包含每位执行人；仍按项目权限过滤。任务列表及导出先按项目、六阶段、模板节点顺序排序再分页，自定义任务排在所属阶段固定节点之后。
- `tasks/{id}/complete/`：reason?/completed_date?/started_date?（仅未记录开始日期时允许同时补录），实际完成日期不能晚于今天，旧客户端省略时用确认当天；completed_at仍保留系统提交时刻，对应专业主管或有权项目经理/管理员确认整项完成；完成说明 `reason` 选填（缺省“完成任务”）；六阶段允许交叉推进，不以其他阶段完成作为手动任务完成/重开的前置条件。`assign/`：assignees（兼容assignee）/reason/due_date?/discipline?；省略日期保留原值，null清空，实际批次安装/验收期限不得早于发货日。`cancel/`：reason；`reopen/`：reason、assignees?，省略执行人时保留并重验全部原执行人。重新分配替换完整执行人集合，审计保留变更前后人员；同一任务多人同时确认仍仅完成一次。生产经理仅管理assembly/test/install/service，验收仍必须从交付登记；安装不可取消，已验收安装及已交付生产阶段不可重开。
- `tasks/{id}/start/` 接受 started_date/reason?（选填，缺省“开始任务”；`start-date/` 更正仍须原因），对应专业主管或有权项目经理/管理员记录手动任务的实际开工日；仅待完成且未开始可用。`start-date/` 接受 started_date/expected_started_date/reason，由对应专业主管或有权项目经理/管理员补录已完成任务或更正未结束/已完成任务开始日，快照过时拒绝覆盖。started_at为首次登记时刻；更正保留该时刻和前后日期审计。不能晚于今天或已知实际完成日；安装不早于发货，售后不早于售后发生日。汇总节点与批次验收从实际业务办理，不提供手动开始。
- `tasks/{id}/reschedule/` POST due_date/reason（均必填，需 Idempotency-Key）：只改待完成任务的计划完成日期，执行人与专业不变；权限与重新分配相同（对应阶段的任务管理岗位，生产经理仅限装配/调试/安装/售后），新日期不得与原日期相同，批次安装/验收任务不得早于本批发货日。计划日期不影响按交付事实汇总的自动节点，改期与重新分配不重算里程碑（取消、重开仍重算）；成功后站内通知执行人，审计 `task.reschedule` 保留原日期、新日期与原因。`tasks/{id}/edit/` POST title/description/reason（reason 必填，权限同上）：只改任务名称与完成要求，自动汇总节点不可改，审计保留原文。`tasks/?started=true|false` 筛选待完成任务中已/未记录实际开始日期的部分（“进行中”不新增状态值）。
- 列表、详情及导出返回 started_date/started_at/elapsed_days/schedule_variance_days。历时为实际完成日减实际开始日加1（自然日含首尾，同日为1天）；待完成任务算至今天，已完成缺少任一实际日期时为空，已取消任务不再计算。计划偏差为实际完成日减计划完成日，正数延期、负数提前、0按期；待完成任务只显示已逾期天数或未逾期，不显示虚构提前。未设置计划日期则不计算偏差。由日期实时派生，不按人数乘算，不新增人天、TimeEntry或人工成本。重开保留原开始日期，清空完成日期后历时继续累计，包含返工。已开始任务不再作为未使用记录直接删除，须结束后按原归档规则处理；发货后已开工的生产阶段任务不能通过取消绕过后续发货校验。
- 任务的 due_date 在页面与导出中显示为“计划完成日期”，其后展示 completed_date“实际完成日期”。旧手动任务不从点击时间推算实际日期；迁移只从实际交付/验收记录补齐对应业务节点。`tasks/{id}/completion-date/` 接受 completed_date/expected_completed_date/reason，由对应专业主管或有权项目经理/管理员为已完成的手动任务补录或更正；原值不一致拒绝并提示刷新，保留原完成提交时间和日期前后值审计。重开清空当前完成日期，原值保留在完成及更正审计中。
- 安装实际完成日期不能早于本批发货、不能晚于已登记的验收；验收不能早于已知安装实际完成日。售后完成不能早于售后发生日，不受原批次验收日上限限制。三个自动汇总节点分别取全部发货、全部安装完成、全部验收的最晚实际日期；历史安装日期未齐时保持日期空值。更正安装日期同步更新汇总，不能直接修改自动汇总或批次验收的完成日期。日期登记本身不产生工时或人工成本。
- 已有交付时，首批发货前已存在、已完成或已登记工时/领料的发货前阶段任务不能取消；首批发货后新建且未开工的阶段任务可由项目经理/管理员填写 `reason` 取消（生产经理403），取消后不再阻断后续发货。
- 固定节点shipping_dispatch/site_install/site_acceptance分别由全部设备实际发货、全部批次安装任务完成、全部批次实际验收同步状态。不能手动完成或记工时，不能取消/重开已完成汇总节点；取消待办只退出计划，不撤销业务事实。实际发货、安装完成/重开、验收与模板生成在项目锁内同步。自动节点的跟进负责人不替代实际批次安装/验收责任人。
- `tasks/{id}/time/`：date/hours/reason?/user?；工作内容选填（缺省“登记工时”），更正、冲销仍须原因；仅对应专业主管、参与项目内的生产经理（限装配/调试/安装/售后生产类任务）或有权项目经理/管理员统一登记，按实际人员和工作日代录，不要求主管是执行人；员工不能自录，导入和更正遵循同一权限。每日净工时≤24，按当时费率快照计成本；生产经理响应隐藏hourly_cost/cost。
- 工时登记成功回执返回 `id/task/date/hours/user_name`，沿用幂等请求回放；前端显示本次实际保存值，直接打开任务工时明细。
- 任务列表、详情、导出返回 `logged_hours`（净小时）和 `time_entry_count`（含冲销的流水条数），从原工时聚合，无逐行查询。`GET tasks/{id}/time-records/` 按任务项目范围鉴权，支持分页及 `mine=true`；返回工时原记录、冲销、更正和 `archived` 标记，按提交时间倒序。`summary.logged_hours/my_hours` 为整项/当前人员全部分页净工时，含移出默认列表的历史事实；不按任务历时生成工时，金额仍按原岗位过滤。
- `time/{id}/amend/`：date/hours/reason，对应专业主管或有权项目经理/管理员更正，hours=0 撤销。冲销+替代记录保留历史与原费率，重复更正拒绝。
- `projects/{id}/ship/`：quantity/date/installer/acceptor/note（installer/acceptor 缺省为项目负责人；所选人员或缺省负责人已停用时按该字段返回 400，任务执行人同样按 assignee 字段返回 400），原设计/装配/调试必需阶段全部完成，已安排的采购跟进和发货前手动任务完成或取消，且累计领料覆盖本批数量后才可发货，创建安装与验收任务。可选 `install_due_date`、`acceptance_due_date`（不得早于发货日期），写入自动生成的安装/验收任务期限；留空保持无期限。成功响应对金额可读人员另带 `receivables`（未收应收节点 entry/title/outstanding/due_date/overdue，无未收为空数组），其他人员不返回该字段；只提示，不改变发货规则与权限。
- `deliveries/{id}/accept/`：date/reason，经理确认安装完成后的验收；每批独立保修截止日。`reason` 选填（缺省“交付验收”）。
- 代采购项目（`project_type=trade`）：签约时 `sales/{id}/sign/` 传 `project_type=sales|trade`（仅新建执行项目时有效），已签约项目可在首次发货前用 `projects/{id}/edit/` 在 sales 与 trade 之间更正，改为 trade 前须处理未完成的设计、装配、调试、安装任务。不用 BOM、台数和生产任务，里程碑只有采购、发货、客户签收；采购审批、应收应付、发票、对账和毛利与销售项目相同。`readiness` 的 `ship` 改查可发货物，并返回 `goods={warehouse[], direct[], can_finish}`。
- 代采购的 `projects/{id}/ship/`：`mode=warehouse`（缺省）按 `lines[{item,quantity}]` 发本项目已领料出库的货，省略 lines 表示全部，生成客户签收任务，签收走 `deliveries/{id}/accept/`；`mode=direct` 按 `purchase_lines[{line,quantity}]` 登记供应商直发，`signed_by` 必填，同一事务完成采购收货（库位「供应商直发」）、项目出库和验收。登记人批准过所选采购单时 `document`（分类 delivery 的客户签收单）必填；签收单一份只用于一批，登记后不能删除。`final` 为 true 表示合同货物全部发完，仍有未到货采购时返回 409；分批发货的 `quantity` 记 0，最后一批记合同台数，因此「首批发货」「全部发货」起算的应收沿用原规则。最后一批漏登记 final 且已无货可发时，用 `{mode: finish}` 补登记。
- 带遗留发货：销售项目的发货缺口只有生产任务、跟进任务和配套领料时，`readiness` 返回 `open_items[{key,title,owner,due_date}]`，`ship/` 可带 `open_items={reason, owner, due_date, lines?[{key,owner?,due_date?}]}`，由项目经理决定并通知总经理和各负责人。没有 BOM、超过合同台数、累计配套超过 BOM、逾期款未放行仍拒绝。`material_requirements` 只记实际领出的数量；缺口逐项写入整改清单（`due_date`、`task`、`item`、`quantity`），任务完成或补领满足后自动关闭，补领数量计入已交付。同一缺口在后续批次只更新原项。未关闭项在验收时只提示，结项时拦截。
- `batch-approvals/` GET 列出本人可批的采购、报销、预付款核准和总经理审批（不含重要改动和工资发放），每行带 `version`、`blocked`（须回原单写原因：超预算、高于协议价、本人申请、管理员代批、有修改申请）、`warnings` 和 `note`；POST `items[{type,id,version}]`（需 Idempotency-Key）逐单走原审批服务，各自独立事务，返回每张的 `ok` 和 `message`。`version` 与当前不符的跳过。仅审批岗位可用。
- `delivery-notes/`、`delivery-notes/{delivery}/`：客户送货单，由发货批次投影，不另建单据。管理员、总经理、仓管看全部，项目经理和生产经理按项目范围，销售经理限本人销售单；其余岗位 403。GET 列表支持 `search`；详情返回客户名称、合同号、销售单号、设备与配套物料、`receiver`（`source`：saved 本批已保存 / previous 同项目上一批 / customer 客户档案），不含金额、税号和银行信息。POST 保存 `receiver_company/receiver_name/receiver_phone?/receiver_address/expected_updated_at`，写在 `Delivery` 上并留审计，不回写客户档案；项目已取消或版本过期返回 409。
- `deliveries/{id}/ship-date/`：更正登记错误的发货日期，仅项目经理、总经理、管理员（项目范围内），项目状态 delivering/warranty。GET 返回 shipped_date、earliest/latest（日期及来源说明）和已按发货日期起算、未收清的应收 entries（不含金额，adjusted 表示财务已单独调整）。POST date/expected_date/adjust_due_dates（布尔，缺省 false）/reason（必填）：不早于签约日期，不晚于今天及本批安装、验收事实；expected_date 与当前值不符返回 409。同步发货里程碑日期；仅 adjust_due_dates 为 true 时重算 first_shipment/all_shipped 节点，跳过 adjusted 和已收清的。entries 的 pending_due_date 为按当前发货日期应有的到期日（已一致为 null）；date 与当前值相同时仅在 adjust_due_dates 为 true 且确有可补算节点时接受，否则 400。返回改动的 entries，审计 delivery.ship_date 与 entry.due_date。
- `deliveries/{id}/corrections/` GET 返回 `undo_accept/undo_ship/undo_finish`（各自的拦截原因列表，空为可办）、`manual_punch`、`receivables`、`updated_at`。`undo-accept/`、`undo-ship/`、`undo-finish/` POST reason（必填）/expected_updated_at?，仅项目经理、总经理、管理员（项目范围内），项目状态 delivering/warranty；不可办返回 409。只能撤最近一批，销售项目须先撤验收；有未取消售后任务、净工时不为 0、日期已锁账时拒绝。撤销发货软删除批次、整改项及安装、验收任务，领料出库不变；直发按 `direct_source` 在同一事务冲回出库和收货，沿用 `reverse-receipts`、领料冲回的全部校验。事件不再成立的应收清除 `triggered_on`、保留到期日，启用 `boss_due_date` 时这类撤销转总经理审批。通知总经理，应收有变化时通知财务。
- `deliveries/{id}/punch-items/{item}/edit/`（stage/title/owner/note/due_date）与 `remove/`（reason 必填）：项目经理、生产经理、总经理、管理员；随发货自动登记的不能改 title、不能删除，负责人和期限必填。`metadata/` 另收 note，以及直发批次的 signed_by/document（仅项目经理以上，reason 必填）。
- `boss-approvals/{id}/revoke/` POST reason（必填）：总经理或管理员把尚未付款、签约、发货的已批准审批退回待审批，列表返回 `can_revoke`；重要改动不适用。
- `projects/{id}/service/`：delivery/date/title/description/assignee/due_date/fee/fee_due_date?。due_date 为维修截止日，收费时页面独立填写客户付款到期日 fee_due_date，保存到原售后应收；旧客户端省略时以售后业务日期兼容，不再使用维修期限。任务保留完整标题，应收摘要按字段长度截取并保留任务关联。质保期内（含截止当天）可登记收费售后，仅项目经理/管理员，且须填写 `charge_reason`（非质保责任原因，记审计）；期外收费为正数并生成应收，期外免费（fee=0）须由项目经理填写 free_reason 并记入审计，不生成应收。生产经理仅可为参与项目已验收保内批次创建fee=0售后；过保或非零费用请求403，由项目经理确认。生产经理可派工既有收费售后并确认完成、登记工时，但其取消/重开涉及账款，必须由项目经理操作。售后材料、工时纳入实际成本。

## 收付款与附件

- `entries/` GET（经理/财务/管理员）；`entries/expense/` 财务 POST project/title/amount/due_date。
- `entries/{id}/pay/`、`refund/`：amount/date/reason/method?/account?/reference?/document?，金额为正，由服务器检查余额和方向。收款/付款 `reason` 选填（缺省“登记收款”/“登记付款”），`refund/` 退款仍须原因。
- `entries/{id}/adjust-due-date/` POST due_date/expected_due_date/reason（仅财务/管理员，需 Idempotency-Key）：调整未取消应收的到期日（如合同约定发货后/验收后 N 天付款），只改到期日，金额与已收流水不变，审计 `entry.due_date` 保留前后值与原因。起算事件未发生的节点同时调整预计日期，事件发生后仍按事件日期加天数重算；已起算的节点调整后不再自动重算。
- 应收列表返回 trigger/trigger_label/trigger_days/planned_date/triggered_on/awaiting_trigger；起算事件未发生的应收 status 为 `awaiting`，到期金额、逾期余额（列表汇总、经营报表、工作台到期结算、`reports/?view=aging`）都不计入，`reports/?view=cash30` 按预计日期列入回款预测并标注「预计待收 · 待〈事件〉」。补充协议增额节点同样可选起算事件（不含 signed）。`expected_due_date` 必须等于当前到期日，否则 409 提示他人已调整；新日期不得与当前相同；原因必填；采购应付、费用、已结清或待退款的应收、已结项/取消项目的款项拒绝。
- 手工登记（pay）带银行流水号（`account` 与 `reference`）时：同一款项已有同账户、同流水号、同方向、未冲销且未与银行记录匹配的收付款则拒绝；若已存在同账户同流水号同方向的未作废银行记录，本次金额不得超过其未匹配余额（扣除其他未匹配的同号登记）；跨款项拆分允许；输入错误先于重复判断报告。超额提示按方向：应收“收款超过当前未收余额”，应付/费用“付款超过当前未付余额”。
- `cancel-expense/`：reason；`payments/{id}/reverse/`：date/reason。通过冲减及冲销保留历史，不物理删除。
- `payments/` 与 `time/` 的 `reversed_by` 为关联冲销记录 id，未冲销为 null；与 `reversal_of` 一起供页面展示原记录、冲销记录及有效记录，后端仍独立校验重复操作。
- `documents/` multipart POST project/category/file（20MB 上限）。分类 drawing/contract/receipt/delivery/other；合同经理上传，凭据财务上传；敏感分类仅金额可见角色读取。
- `documents/{id}/download/`：鉴权下载，无公开 media 路由；返回附件流、private/no-store、nosniff。
- `documents/{id}/remove/` POST reason：软删除误传附件，保留记录、文件本体与 `document.remove` 审计；上传人或项目经理（项目已结项除外）可删，已作为收付款流水、补录凭证、对账单、补充协议、归档采购合同依据的附件及已结项项目拒绝。锁序固定为项目 → 采购/销售单 → 附件。
- `documents/remove-batch/` POST documents[]/reason：与 `remove/` 同一授权与拦截（共用 `_lock_for_removal`/`_remove_locked`），一次事务、一个幂等回执，1～50 份附件，重复编号、空列表或超过 50 份返回 400，看不到的附件返回 404；任一份被拦截则整批不动，提示写明文件名（例如「别人的.pdf」：只能删除本人上传的附件）。加锁按项目、采购单、销售单、附件的主键升序。返回 `{removed, documents}`，每份写一条 `document.remove` 审计。与管理员 `record-deletions/` 不同，不进入“已删除记录”。
- `documents/{id}/preview/?sheet=N&page=N`：鉴权只读预览，与下载共用原单据、项目及敏感分类范围；每次重新授权，错误响应同样 private/no-store、nosniff。不新建预览表或持久缓存，不执行公式、宏或外部链接。公共返回 `name/kind/warnings`；XLSX/XLS/CSV 返回可见 `sheets[{index,name}]`、`sheet`、`columns`、`rows[{number,cells}]`、`page/page_size/total_rows/total_pages`；工作表从0编号，默认首个可见页，页码从1开始，每页100行，最多10000行、100列。DOCX 返回按100个段落/表格分页的 `blocks[{kind,text|rows}]`；TXT返回 `text`。单元格值均为纯文本，保留常见数字、日期及前导零格式；仅显示已保存公式结果，不还原Office完整排版、图表或嵌入图片，超限与未计算值明确提醒。
- PDF及PNG/JPEG/GIF/WebP/BMP预览返回 `file_url`，指向 `documents/{id}/preview-file/`；文件流再次鉴权，按扩展名及文件签名白名单返回正确类型，inline、private/no-store、nosniff及限制性CSP，不内联HTML/SVG。PDF由前端随包提供的PDF.js、字体及解码资源显示，文件不送第三方网站。源文件仍不超过20MB；Office展开不超过64MB、1000部件，文字响应最多20万字符。损坏、加密、缺失或无权限返回中文错误；不支持格式返回 `kind=unsupported/message`，提供下载或转PDF说明。
- PDF worker通过构建产出 `.js`，兼容现有原生及Docker Nginx的MIME配置；使用JavaScript解码回退，不启用WebAssembly执行，也不放宽现行CSP。字体、CMap及解码资源随前端目录完整分发。
- 销售/采购附件、项目附件及单据侧栏、表单内已选附件、收付款原始/补录凭证、补充协议、对账附件和采购签署文件统一使用预览窗口，保留下载原文件。切换文件、离开页面或退出登录清理旧内容，异步旧响应不可覆盖新选择。使用说明见 [附件在线预览](ATTACHMENT_PREVIEW.md)。
- `workbench/` GET：tasks 与按角色可见 approvals/receipts/drafts/settlements，每组 count 和前 20 条 results；数量统计为全量，已取消项目的待退款仍保留。production_manager另有 `production_tasks` 组，查询生产管理范围项目的assembly/test/install/service未完成任务，支持相同bucket、分页、overdue_count/today_count；与本人tasks可能重叠，不相加统计。
- 工作台“我的销售订单”排除关联项目已结项/取消及已删除的销售单，已验收/结项项目的销售单不按交期标逾期；审批与预付款核准桶排除本人申请（管理员保留并标注“本人申请，需填写例外原因”）；待结算优先显示当前到期金额并同时显示余额。
- 工作台新增待办类别（均支持 bucket 与 `*_page` 分页）：`quoted_sales`（销售经理，本人已报价待签约的销售单）、`sale_receivables`（销售经理，本人销售单关联项目的已到期未收应收，逐行带 `sale_code`，不含已取消和已结项/取消项目）、`handover_projects`（项目经理，本人负责、执行中但尚无任务计划或尚无 BOM 的项目，`missing` 列出缺任务计划/BOM/预算）、`approved_purchases`（采购员，本人已批准、尚未归档合同的采购）、`shortage_projects`（采购员，范围内执行中/交付中项目仍有缺料的 BOM 行数，按最早需求日期排序，口径同“从 BOM 多选下单”）、`revision_reviews`（采购岗位，范围内有待确认换版改单明细的已批准采购，无则不返回）、`obsolete_parts`（仓管、BOM 维护与采购岗位，范围内未结项目仍有旧版待处理的项目，含 pending_stock、pending_issued 与旧→新编码，无则不返回）、`contract_updates`（采购岗位，范围内已批准、部分收货或已收货、有已归档合同且最近归档后又按新图改单或取消余量使合同内容变化的采购，无则不返回）。`tasks` 组另返回 `overdue_total`：本人逾期任务与本人负责确认的逾期任务按任务去重后的总数，任务逾期卡片以它为准。

## 评审整改补充契约

- `projects/{id}/bom-impact/` GET，经理/管理员可读。返回按物料汇总的需求、已领、在途、当前最低可改量和未完成采购链接；不创建新的变更台账。减少用量先取消采购余量、处理隔离品和退回未用材料；已交付所需材料不能退。
- 采购反审（迁移 `business.0031_stockmove_receipt_reversal`）：`purchases/{id}/unapprove-check/` GET（采购审批岗位、项目范围，只读）返回 can_unapprove、problems（每条写明原因和处理办法）、receipts[{id,item_code,item_name,unit,quantity,location,received_date}]（将冲回的收货）、payable（将作废的应付余额）、contract_versions；`purchases/{id}/unapprove/` POST `{reason}`（必填，操作名 `purchase.unapprove`，需 Idempotency-Key）：项目执行中/交付中/质保中，单据为 approved/partial/received；申请人不能反审本人采购，管理员须写原因（与批准同一 `independent_approval` 规则）。锁顺序：采购明细 → 物料（主键）→ 库存行（主键）→ 应付，锁内重新校验：已付款或有退款、有未作废对账单、有隔离待检、有采购退货、已登记采购质保、含换版明细（revision_*）、库存不够按退货后净到货冲回、冲回后不够其他项目已到货未领量（`claimed_by_others`）任一存在则 409 并列出全部原因。通过后每条未冲回的收货写一条 `StockMove(kind=receipt_reversal, source=原收货)`：quantity 为负，value 为按当前移动平均出库的负金额，supplier_credit 为原收货金额，差额与采购退货同口径进本项目 purchase_return_variance；明细已收、已取消清零；应付 `credit_amount=amount, cancelled=true`；单据回 draft；审计写 reason/self_approval/previous_status/receipts/payable。`receipt_reversal` 与 `purchase_return` 同属收货贷记（`RECEIPT_CREDIT_KINDS`）：付款计划、预付超额、到期应付、月度应付、对账收货金额、项目成本退货额都按它冲减。被冲回的收货（`live_receipts` 之外）不再出现在采购明细收货批次、质保可登记批次、最近入库日期，不能再采购退货（409）或作为质保补换货收货（400）；`moves/` 每行返回 `reversed`。重新批准时沿用原应付行，按新金额重新起算（未作废的应付已存在则 409）。处理记录含 `purchase.unapprove`。
- 入库、领料单据反审与红冲（`services/document_reversal.py`，迁移 `business.0056_stock_document_reversal`：`StockReversal` 登记表、`IssueSlip.replaces`）：方式由服务端判定，当月、未锁账、无后续业务为 `reverse`（反审），单据不在本月、已锁账或已有部分退料（领料单）、付款或发票（收货）为 `red`（红冲）；`PURCHASE_APPROVERS` 在项目范围内两种都可办理，仓管只能反审本人经手的单据。`issue-slips/{id}/reverse-check/` GET 返回 allowed、mode、mode_reasons、problems、lines；`issue-slips/{id}/reverse/` POST `{mode, reason}`（操作名 `stock.reverse_slip`）对每条领料流水写一条 `return`（source=原领料），退回未退数量和剩余全部成本，可退量、BOM 已领量、项目成本沿用退料口径；已随设备交付的 BOM 物料不能冲回。`stocks/bom-issue/` 可带 `replaces`（原单须已冲回且未重开，可换项目）。`purchases/{id}/reverse-receipts/` GET 逐次列出未冲回的收货及 mode、problems；POST `{receipts:[{id, mode}], reason}`（操作名 `purchase.reverse_receipts`）每次收货写一条 `receipt_reversal`，supplier_credit 按累计收货金额的舍入差计算，明细已收数量扣回、单据状态重算，应付不变；有未作废结算对账单、采购退货、质保、换版明细、让步接收、库存不够或会占用其他项目到货时 409。提交的 mode 与锁内判定不一致时 409，要求重新确认。一张单、一次收货只能冲回一次（一对一约束）；反向流水日期均为办理当天。
- 已批准采购变更单价（`services/purchase_amend.py`，无迁移）：`purchases/{id}/amend/` GET（PURCHASERS、项目范围）返回 code、expected_updated_at、can_increase、payable、paid、invoiced、reconciled、minimum、lines[{id,item,quantity,unit_price,amount,blocked}]；POST `{expected_updated_at, reason, lines:[{id, unit_price}]}`，需 Idempotency-Key，状态限 approved/partial。只改无收货、隔离、取消、退货、换版的明细（否则 409 列出全部被拦明细并提示反审）；应付 amount 同步增减，扣除抵减后不得低于已付款、未作废发票、未作废对账核准额中的最大值；任一行调高单价须 PURCHASE_APPROVERS、与申请人独立（管理员例外须写原因），保存后项目预算超额则 409。审计 `purchase.amend`（lines[{line,item,quantity,before_price,after_price}]、delta、before_payable、after_payable、increase）。`purchases/{id}/note/` POST `{note, reason?}`（PURCHASERS，approved/partial/received）只改说明，审计 `purchase.note`。两者都进入 handling-history，单价与应付仅对 PURCHASE_MONEY_READERS 返回。
- 销售合同变更记录（`services/sale_history.py`，无迁移）：`sales/{id}/change-history/` GET 返回 `{current_version, events:[{key,date,actor,operation,label,reason,version,changes:[{field,before,after}]}]}`，按时间升序合成 sale.sign/correct/unsign/transfer/info/cancel 审计、ContractAmendment 台账，以及关联项目的 project.delay 与 project.edit（只取与合同共用的字段）；sign、correct、amend 各加一版。无项目金额权限时省略金额字段。`sales/{id}/info/` POST `{requirements, reason?}`（SALES，已签约，销售负责人或有项目权限的经理）同步修改销售单和项目的需求说明，审计 `sale.info`。
- 采购列表/详情另返回 `created_by_name`、`submitted_by_name`（最近一次提交人）、`returned_action`、`returned_note`：仅草稿，按审计取最近一次“退回修改 / 同意修改申请 / 反审”（之后重新提交即清空），note 为“谁 月-日 时:分 方式：原因”。工作台采购草稿同样返回，前端把有退回记录的草稿排入今日待办。
- `purchases/{id}/reject/` POST reason，经理将待批准采购退回草稿。`edit/` POST expected_updated_at/reason/supplier?/due_date/note/lines[{id,quantity,unit_price,due_date}]，采购权限仅改草稿，保留原明细ID，重新校验BOM总缺口、金额及版本；关联 BOM 行调增数量时与按缺料下单同一缺口口径（扣除已领、在途及在库可领），超出返回 409“采购数量超过当前缺口”，只改单价、交期或调减不受后到库存影响；不得漏行或重复行，重新提交后才可批准。草稿 `edit/`、`submit/` 与 draft/submitted 的整单 `cancel-remainder/` 另限建单人本人或项目内 PURCHASE_APPROVERS（`supply.draft_owner_allowed`；无建单人的历史单按采购岗位），否则 403；采购单序列化返回 `can_edit_draft` 供前端隐藏修改、提交、作废。
- `purchases/{id}/delivery-plan/` POST expected_updated_at/reason?/lines[{id,due_date}]，说明 `reason` 选填（缺省“更新到货计划”）；采购权限维护已批准/部分收货的未完成明细承诺日期；不改变原应付期限。工作台为采购及仓库提供逾期未完成明细对应采购入口。
- `purchases/{id}/quality-accept/` POST location/reason?/lines[{line,quantity}]，仓库将隔离数量转入合格库存（说明选填，缺省“隔离品合格入库”），数量不能超过隔离余额；合格入库日期（received_date）不得早于该明细最近一次隔离到货日期。`quality-return/` POST reason（必填）/lines[{line,quantity}]，仓库将隔离品退回供应商，继续保留待补货数量及原应付；不再补货需采购另行取消余量；退回后按合格收货与隔离数量重算状态，都没有时回到“已批准待收货”。隔离余额未清不能取消余量。`handling-history/` GET 沿用采购可读角色，分页展示上述动作的人员、时间、原因，不向仓库暴露价格。
- `sales/{id}/amend/` POST expected_updated_at/reason/document/date/amount/equipment_quantity/warranty_months/milestones?/credits?。经理提交正式补充协议，document必须是同项目合同附件；amount为变更后总额。增额milestones[{title,amount,due_date}]合计必须等于差额；减额credits[{entry,amount}]必须指向同项目合同应收，合计等于减少金额且不超过原款项可抵减额。已收款抵减后保留负余额供财务退款。无金额差额时不允许节点或抵减。已发货不能改变总设备数；质保仅改变后续批次。原签约金额original_contract_amount保留，ContractAmendment不可变记录保存前后快照与附件，现行contract_amount作为协议后的事实投影。`amendments/` GET 返回协议记录，仅销售可读角色可访问。失败回滚全部应收、协议、审计及ActionReceipt。
- `projects/{id}/forecast/` POST remaining_labor/remaining_expenses/expected_revision/reason，经理维护非负的预计剩余人工与费用。`cost-analysis/`额外返回forecast_revision/remaining_labor/remaining_expenses/forecast_total；未填为null，0为已估算零额。forecast_total=实际+在途+剩余人工+剩余费用，不含未下单材料，不能解释成已确定的完工利润，不生成成本/付款流水。
- 结算method为bank/bank_acceptance/commercial_acceptance/cash/other或空；手工登记（含导入）银行转账必填account与reference，承兑必填reference（票据号码，可带“:子票区间”）。承兑按票据号码和方向查重、不比账户：同款项已有未匹配登记，或金额超过台账同票待核销余额（扣除其他未匹配登记）时拒绝；票据有未匹配的手工登记时，allocate/batch-match 拒绝并提示先匹配。account账户标识和reference银行流水号最长100字符；document为同项目receipt附件，可选且在登记前上传，不能关联其他项目或合同附件。付款流水不可覆盖；项目收付款页提供流水列表和鉴权凭证下载。
- 新采购导入模板末列增加“明细交期”（空时使用订单交期），兼容旧8列；收付款模板追加结算方式、账户标识、银行流水号、凭证ID，兼容旧4列。BOM旧3列遇到同物料多单元时拒绝并提示使用新模板；4列可按物料+单元重复物料编码。
- 项目概览支持折叠并记忆，标签支持query.tab并按项目记忆；工作台带resource/focus定位单据。列表搜索及模块项目筛选在当前浏览器会话保留。直达接口仍执行角色和项目权限。

过滤字段以各 View 的 filterset_fields 为准。列表与动作都由后端执行角色和项目范围校验。采购价格仓管不可见，普通成员不可访问采购、库存、收付款或成本接口。

### 列表界面筛选补充（2026-09-10）

- 全部业务列表、报表及表单明细统一显示序号：分页列表按当前筛选/排序结果连续计数，单据明细按当前行顺序计数；序号仅供界面定位，不作为记录ID或业务编号，不参与提交和导出映射。导入及表格附件沿用原文件行号，合同沿用原明细序号。宽表统一提供横向滚动条及左右查看按钮，窄屏解除固定列遮挡；编辑卡片显示行/项序号，不挤压输入字段。复用 `BusinessTable` / `TableScroll`，后续业务表格沿用同一控件。

- 用户列表支持 `search`（账号、姓名）、`is_active` 和 `role`；角色匹配主岗位及兼任岗位，管理员选项包含超级管理员。仍仅管理员可读取和维护用户。
- 库存列表支持 `search`（物料编码、名称、规格、品牌），以及 `location`、`item__brand`、`item__part_type`。响应中的 `specification/brand/part_type/unit` 只读派生自物料，不重复维护。库存金额按岗位过滤：库存列表、详情及导出的 `value`（导出列“库存金额”），以及不归属项目的期初、盘点流水的 `value/supplier_credit`，只对管理员、财务、采购员、采购经理和获经营报表授权的总经理（manager 且 management_reports=true）返回；普通项目经理、仓管不返回。关联项目的流水金额仍按项目金额范围。
- 款项列表支持 `search`（款项标题、项目名称和编号）和 `unsettled=true`。未结判断为原金额不等于冲减加净已结算；负余额待退款同样保留，不以大于零过滤退款。沿用原项目范围与金额权限。
- 列表查询、分页、导出复用已应用的同一组筛选参数；状态页签不改变单据状态。

## 第二轮经营与操作完善（优先于上述旧字段说明）

- `forecast/` 增加 remaining_materials。完整预测=实际+在途+剩余材料+剩余人工+剩余费用；缺任一值返回null。旧客户端不提交材料时保持未完整估算，不能默认为零。材料必须排除已计入实际及在途部分，并覆盖预期领用共享库存和未下单需求。返回forecast_at/forecast_by/forecast_stale；项目、BOM、采购、材料流水、工时、费用变化或超过30天提示复核。
- 采购新建及草稿修改增加payment_due_date；批准生成应付使用该日期。兼容旧单据留空沿用原订单交期，页面明确提示。交期调整不改变应付期限。采购模板含付款到期日列（当前列序见“采购账期与到期投影”），兼容不含该列的8/9列旧模板；同组付款期限必须一致。next_delivery_date为未完成明细最早到货日期，工作台使用该日期。
- `payments/{id}/attach-evidence/` 财务POST document/reason，项目锁及ActionReceipt保护，关联同项目receipt附件。重复关联拒绝；同键回放一次。PaymentEvidence追加不可变关系，原Payment及凭证不覆盖，闭项后允许补纸面证据。列表evidence返回文件名及补录原因、人员时间；下载仍经原鉴权接口。`reason` 选填（缺省“补充收付凭证”）。
- `ship/` 增加可选materials[{item,quantity}]。多单元必须明确本批配套；同配置可留空按累计设备比例计算。服务端检查项目BOM、正数、不重复、累计数量不超过BOM及实际领料。最后一批必须覆盖剩余BOM。Delivery.material_requirements保存本批快照；退料保留已交付所需数量。旧批次无快照沿用历史比例，不补造历史事实。
- `bom-change-preview/` 经理POST与revise-bom相同数据，返回变更前后、差异、需处理数量、can_apply/blockers及原采购入口；调用原服务在事务内校验后回滚，不能持久化审计、编号或ActionReceipt。最终保存仍独立重新校验。
- `cost-sources/` 金额可见角色GET category=materials/labor/expenses/purchase_return_variance，分页读取原记录，按成本贡献降序。负数保留退回和冲销含义，不创建成本台账。
- 工作台接受各组名_page正整数参数，组内分页仍保留原权限与待办条件。直达详情提供当前角色可执行动作，普通列表保存保持页码，改变筛选或每页数回第一页。移动端主菜单使用抽屉，桌面保留侧栏。
- 采购处理历史追加不含价格的数量及后续处理说明；合同协议以中文前后差异、附件名称与鉴权下载呈现。报表风险数字可筛选，项目金额可进入原业务页追溯。
- 运维检查入口和企业脱敏订单验收清单见OPERATIONS_AND_PILOT.md；企业实际订单、告警接收渠道需由企业提供，不以模拟验收替代。

## 销售与采购单据附件

- `POST /documents/` 继续使用 multipart、`category`、`file` 和幂等键；`project`、`sale`、`purchase` 三选一，不能同时关联多个目标。历史项目附件保留原关联；新销售/采购附件只维护单据归属。
- 未签约销售可上传。销售经理仅读写本人销售单附件，管理员/项目经理可维护，财务只读；采购附件由管理员/项目经理/采购员维护，财务只读。仓库、普通成员无销售/采购附件权限，分类为“其他”的文件同样受单据权限控制。
- 单据附件支持合同、其他（报价及技术资料），不混入项目结算凭证。取消单据及关闭项目不能新增附件；原文件保留，可继续按权限下载。每次上传追加记录，单文件上限 20 MB，文件路径不公开。
- `GET /documents/?sale=ID`、`?purchase=ID` 读取单据附件；`?project=ID` 按原关联汇总项目及其销售、采购附件，签约后自动可见，不复制文件。序列化的 `project` 为实际所属项目，`sale/purchase/source` 标明来源。列表、元数据导出和下载共用权限过滤。
- 补充协议可关联当前销售单上传的合同或原项目合同，不接受采购合同。财务凭证继续沿用原项目附件流程。

## 历史接续与经营数据检查

- 财务、管理员通过 `GET /api/business/entries/history-review/` 读取原有应收、应付，不新建结转单。可传 project、search、cutoff、page 和 state（open / settled / suggested / ambiguous / unreceived / all），每页 50 条。日期按采购下单日、签约日或款项到期日筛选，收付余额反映当前净额。结清留档是查询条件，冲销后重新计算。
- 候选先在公司范围比对户名、方向和金额，再筛选项目及分页。有手工登记先核对本方账户与原流水号。未核实、作废和未来流水不提供候选。同名同额有歧义、项目不符或部分分摊时提示复核。推荐本身不记账。
- `POST /api/business/entries/history-preview/` 传可选 project 以及 1 至 100 行 items。每行填款项 entry、正金额 amount、银行流水 bank，新增采购付款需提供已确认的 reconciliation。仅真实现金可用 date、reference 代替 bank。返回逐行计划和绑定操作人、项目与计划的 15 分钟 token。
- `POST /api/business/entries/history-confirm/` 原样提交明细、项目、token 和核对依据 reason，沿用幂等键、锁、对账、银行匹配与原收付款规则。余额或计划变化拒绝确认，任一行失败整批回滚。返回 created、matched、skipped。已匹配的相同款项与流水按金额核对后跳过，原登记只匹配，现金按同一款项的原凭证核对。无自动清账或批量改写原记录。
- 经营报表 company.health 按全公司检查账户覆盖、未认领收支、往来及成本资料，不返回银行明细。资金预测 opening_cash.complete 标明是否适合自动带入，stale_pending 单列预计日期已过的未触发应收。缺期初、余额依据早于昨日或存在未归入启用账户的流水时请人工核实。已收部分与在途共用同一应付余额，承兑收付不计入经营现金收支趋势。

### 票据兑付、采购追溯与已验收设备接续

- 财务在收票行使用 `acceptance-bills/{id}/endorse/`。GET 列出同票种同票号未关联的有效付票。POST 传原付票 `outgoing` 和原因可补关联，有未关联历史付票时先核实。新增背书须传实际日期、金额、对手及原因，受原收票与整包余额共同约束。付票已从整包扣除，补关联不再扣款。
- `acceptance-bills/{id}/redeem/` GET 返回当前可用上限，POST 传银行流水、兑付金额和原因。须为到期后或当日真实入账，交易方向、归属和未匹配额度均需有效。撤销沿用银行流水冲销。兑付只关联银行证据，客户应收与供应商应付仍凭原收付核销。在手票额、待核销票额和银行未匹配额分别计算。多张收票共用一票号且付票来源未明时先人工核实。
- `purchases/{id}/trace-links/` GET 返回可确认的行与目标。POST 传采购行、原因和唯一目标。具有本项目管理权限的人员只可给已批准、部分收货、已收货的无关联普通行补录。BOM 限本项目同物料单元，售后限本项目已验收批次的有效任务。已有绑定不可覆盖。关联售后的在途不抵生产缺料，成本取售后任务实际净领退，补关联不会回写库存、应付或历史领料。
- `projects/{id}/carry_delivery/` 仅管理员办理。正式设备项目按原凭证号、数量、发货日、验收日、质保截止日、可选序列号和原因接续建档前已验收批次。已有批次传 `delivery` 核实并补缺。新增不超剩余台数，按原状态流推进至交付中或已验收，不补发货出库、收付或应收。已结项项目的售后仍遵守原重开和收费规则。
- 项目列表分别展示全部有效任务完成率、设计装配调试完成项数、实际发货与验收台数、售后待办。任务数不替代交付事实。设备质保台账支持原凭证检索，并显示已关联采购行数。历史空字段保持空值，不按日期、金额、物料或名称推断关联。

### 分批核对和历史兼容补充

- 供应商月结按供应商、月份、采购类别和本次 PO 集合复核。当前批记录本批的金额、PO 和业务快照，`prior_checks` 另存前批有效 PO 的快照、复核来源及余额。本批退回或待复核时，前批仍可按已核对 PO 办理。收退货等业务事实变化时，原复核不能授权变更后的单据。旧记录默认无前批映射，继续识别历史整月记录及已有逐单快照，缺少复核人的记录如实标明历史沿用。
- 月结列表和详情返回 `review_token`。复核、退回必须传回当前批次的值。更换批次、审批节点变化或退回重提后，请刷新再办。复核权限由服务端按现有角色、人员和审批节点复验。`review_status=pending_review` 表示后面还有复核步骤。网页及企微财务确认携带批次值和业务快照。原客户端省略确认批次值时，仍需核对业务快照、余额与已复核范围。
- 月结确认按原应付查找仍有效、未用完的结算依据，返回新生成的 `reconciliations` 和沿用的 `reused`。历史同一应付存在多份可用依据时，保留最早一份可选，其余列明原因。月付、逐笔付款和历史补录都复核依据。预付款及退款保留各自的审批规则。候选额不等于实付额。任何历史付款、发票、银行核销和冲销均不因升级而删除或重记。
- 供应商账单比对校验原 PO 和分单号，跨单同料无法判定或合并行规格、单价不一致时提示核对。银行收件目录首次按待办状态取行，只有续跑使用上次返回的时间界限。已入账行不会再次进入待办。现金原凭证统一全半角、空格和大小写后核重。同一款项已有同凭证且日期金额方式一致时跳过，跨款项冲突暂停确认。
- 历史数据核查增加 `duplicate-settlements`、`bom-links`、`unpriced-work`，只读并可导出。工时更正可选 `verified_hourly_cost`，仅管理员可在原费率与成本都为零的工时记录上补正费率。须保持日期及正工时不变，核实当日标准与人员档案一致，保留依据，通过冲销和重记保留原行。
- 经营报表同时显示签约额和其中项目已取消的金额，`effective_signed` 扣除已取消部分。工时统计排除冲销双方，标识未计价工时与人工成本待核实项目。到期未核销承兑另列，收货库龄采用业务日期。采购换版重签提醒按已确认换版行和最新归档合同实际差异判断。
- 企微大批月结用个人分页待办合并提醒。`delivery_status` 区分发送请求被接受、合并提醒、可重试、回执不确定，不能据此认定个人已读。旧卡片默认空值，回执不确定时保留待办供本人查询，不自动重复发送。

## 业务对账与银行核对

- `reconciliations/` 财务/管理员 POST `entry/kind/counterparty_balance/approved_amount/basis?/document?/reason?`，kind 为 settlement/prepayment/refund；金额按两位小数字符串，退款对方余额为负数。生成 DZ 编号及原业务快照（发起说明选填，缺省“发起对账”）；列表与详情另返回只读 `created_by`；原业务快照 `snapshot` 只在详情和导出中返回，列表不带；GET 列表和详情仅金额可读角色，支持 `entry/entry__project/status/kind` 筛选及原导出入口。
- `reconciliations/{id}/confirm/` POST reason?（选填，缺省“确认对账”；预付款核准人即发起人的管理员例外仍须原因）。普通对账/退款由财务或管理员确认，预付款由项目经理或管理员核准；原数据变化、差异非零、额度超过可结算金额时拒绝。采购普通结算额度=min(未结余额, 收货净值-原净付款)，不含隔离品；未收货部分必须填写合同依据并申请 prepayment。`void/` 财务 POST reason 作废剩余额度，历史不删除。
- 生成申请时即核验 approved_amount 不超过当时可结算额度，确认时继续复核。对账有效性比较金额、主体ID、合同和账期、收退货、交付及资金事实；显示名称、款项标题和备注的变化不使授权失效，原展示快照仍保留。付款表单默认金额不超过原款项余额及所选确认单剩余额度，服务器锁内独立重算，用户手填金额不被静默截断。
- `entries/{id}/pay/`、`refund/` 增加可选 reconciliation。采购付款和所有退款必须提供同款项的有效确认单；普通客户收款、费用支付不强制。核准额度可分次使用，原单、收退货或其他资金流水改变后重新对账；原操作同键回放仍重新授权，冲销不能恢复旧授权额度。历史付款保留，无需倒补虚构对账。收付款导入追加“对账单ID”第9列，兼容旧4/8列；采购付款缺有效对账仍拒绝导入，不能绕过服务。
- `bank-records/` 财务/管理员 POST `project?/amount/date/account/reference/counterparty/reason?`（说明选填，缺省“登记银行流水”；户名核实 `review/`、认领 `allocate/`、匹配 `match/` 的说明同样选填，缺省“核实户名”“认领银行流水”“匹配银行流水”）；收入正、支出负，账户+银行流水号在有效记录中唯一；手工登记还按华夏交易身份查重：同账户同一银行日期的核心流水号与“日期:核心流水号”视为同一笔，已有任一写法的有效记录（含导入记录）时拒绝，提示原记录 ID，不同日期复用的核心号与其他账户不受影响。记录实际银行事实，不修改 Entry/Payment 或项目成本，可暂不指定项目。GET 支持 project、search，返回 remaining_amount、匹配及退回历史。`void/` POST reason 仅作废无有效关联的误录记录，保留历史后可重新录入正确事实。
- 锁账期间允许新增原始银行流水（含银行文件导入）供核对，不产生付款或更改账款。既有锁定期原始流水的修改、核实和作废仍受截止日期保护；导入遇到锁定期内尚无导入证据的同笔已登记流水时不补写来源证据，原记录保持不变并计为跳过（预览注明“锁账期内保留原记录”），不因此整批回滚，期间重开后再导入才补齐；用历史流水认领并生成 Payment 时，原资金日期仍须通过锁账校验，失败整笔回滚。
- 银行原始文件按银行、本方账号、解析后的时间、金额、余额、对方账号及原流水号识别交易；等价时间与金额写法不能生成重复记录。兼容旧指纹时从旧原始证据重建身份，保留旧指纹、证据、核实和匹配事实；证据不足或存在多个同身份候选时提示核对，不自动合并。旧预览确认在事务内重新规范化，已完成凭据仍按原内容重放。升级沿用停旧进程后启动新代码，不并行运行两版银行写入逻辑。
- 手工收付款与银行导入共用交易身份：有华夏银行原始证据时，原核心流水号、日期加核心号及该条历史导入标识视为同笔，仍核对账户、方向和实际交易日期；不同日期复用核心号分开处理，工行凭证号不作为唯一交易号别名。保留原记录字符串，不覆盖历史事实。
- 同一银行账户的登记、认领、匹配、撤销、退回、导入和结项检查在事务内共用账户锁（结项按项目、款项、排序后的账户、流水行的顺序加锁；推进检查只读不加锁），跨项目也必须等待前一笔提交后重验余额；批量操作先锁全部关联项目，再按固定顺序锁全部账户，避免反向等待。已有手工登记尚未匹配的金额占用该笔银行可用额度，不能被另一项目或无流水号的收付款重复使用。
- `bank-records/{id}/allocate/` POST `entry/amount/reason?/reconciliation?`：仅实际收入，客户收款或供应商退款经原 finance.pay 生成 Payment 后建立银行匹配，事务失败全部回滚；供应商退款仍需有效退款对账。允许分次认领或跨项目拆分，已明确项目的记录不能认领到其他项目。同账户同流水号、未冲销且未匹配的手工收款已存在时拒绝认领，提示先“匹配已有收付款”，匹配后剩余额度可继续认领。
- `bank-records/{id}/match/` POST payment/reason?：匹配已有未冲销、未匹配的银行方式付款，核对账户、方向、流水号（原记录有填写时）和可用金额。允许一条银行记录匹配多笔付款，不新增资金流水。`unmatch/` POST match/reason（必填） 追加撤销匹配，不冲销付款，是解除匹配的唯一入口（不提供 `bank-matches/{id}/reverse/`）；已匹配付款须先解除银行关联后才能冲销，已结项相关项目须先重开。
- `bank-records/{id}/return-unclaimed/` POST returned/amount/reason：未认领收入关联真实银行退款支出，核对账户、对方户名、项目及双方未匹配金额，并分别扣除双方同笔已手工登记但未匹配的金额；仅真正未使用的余款可退回，已登记部分应先匹配，误登记应先冲销。追加不可变关联，不生成虚构项目款项。`reverse-return/` POST offset/reason 追加撤销关联，保留原始银行事实。
- 银行列表仅财务/管理员访问，对账单沿用金额可读权限，附件仍走原鉴权下载；新表为快照、银行原始记录及其关联，既有应收、应付、费用、成本仍只有原业务事实。工作台按角色展示预付款核准、财务对账、银行待认领；已结项项目实际银行流水仍可登记，但相关核销纠错需重新打开。

## 采购账期与到期投影

采购单保存后通过 `GET /api/business/purchases/{id}/contract-preview/` 自动投影打印合同；沿用 admin/manager/purchaser/purchase_manager/finance 的岗位并集与项目范围校验，仅 warehouse/member/sales_manager 等无采购金额读取权限的账号拒绝。合同沿用采购单编号，引用当前公司、供应商、物料、交期、账期和备注，金额由服务端按明细计算；草稿/未批准、已取消和取消余量明确标示，不伪造签署状态。前端采购操作“预览采购合同”打开 A4 页面，可打印或另存 PDF；签署文件上传原采购附件，预览不新增合同金额台账或公开下载地址。

采购合同使用一个连续页面显示双方完整信息、全部物料明细、交付结算、全部合同条款、完整补充约定与签章区。取消“查看合同正文/查看完整附件”切换及“整套打印”勾选，不再摘要或截短长名称、地址、规格与备注；打印/另存PDF直接输出同一完整合同，A4自动分页、重复表头，保留草稿/取消提示。新模板版本2增加非标自动化采购的图纸版本、材料/公差/关键工艺、原厂及替代型号确认、首件与检验记录、整机/模块接口和性能验收边界、变更费用与交期确认、程序参数及技术资料交付、现场服务、保密与知识产权约定。具体技术指标和服务时限由双方技术协议或补充约定明确，不自动填写统一节拍、精度或违约金比例。

质保继续按采购单 warranty_months 计算（默认12个月，当前合同标题与正文统一显示“12个月”），维修更换费用、违约赔偿、不可抗力及争议条款随当前合同快照保存。归档页沿用原鉴权、快照哈希和不可覆盖版本机制：历史归档用同一连续布局展示其原始明细及当时的条款，不注入新版行业条款；新签署版本保存新条款。切换采购单或版本时忽略旧响应，避免错显合同。合同预览与模板文字不改变收货、应付、付款、采购售后或其他业务事实，不新增台账。

- Partner、PurchaseOrder 增加 payment_term（manual/cash/month30/month60/month90/month120/custom）及 payment_days；custom 为0～365自然日。供应商只提供新单默认值，采购创建时保存条款；草稿可改，提交后沿用原审批和退回流程，供应商改默认值不追改已有订单。
- 既有供应商缺项走 partners/supplement-template、supplement-preview、supplement-confirm。下载与预览按维护范围筛选，签名预览限本人 30 分钟，确认锁内核对原编码、名称、版本、空值和税号冲突。禁止建档、覆盖非空值或写金额流水。
- invoices/ai-match 按 completed 排除本次已分析发票，返回待送、重试与来源。批量确认按有效余额重验。已转费用以历史审计和备注双重排除。智能对账确认要求每笔 remaining，银行和承兑原服务写入后在同事务核对余额差并留下逐笔回执。
- 收件目录由 init_system 补齐尚未配置过的流程，停用及软删除不触发补建。管理员用 DELETE inbox/folders/{id}/ 提交当前 revision 和幂等键。锁内检查目录版本、共享及邮件投递和全部收件记录，只有空目录可软删除并记录审计。删除不触碰原件、业务数据或磁盘。
- 自动规则设置仅管理员读取。auto-rules/?preview=invoice 复用本周催票条件，只读返回拟催名单和拦截原因。收件目录确认不授予其他文件人工确认。银行、承兑汇票、发票、供应商对账单可向 inbox/folders/{id}/upload/ 提交 file 和 trial=1 试识别。按目录岗位检查，只返回样例和提示，保留必要的模型调用及认列记录，不返回确认凭据，不自动入账。
- 供应商和双用途单位新增、编辑、重新启用时，合并现有数据后校验电话、邮箱、税号非空。允许单独停用历史缺项档案。纯客户三项选填。往来单位导入模板末尾增加税号列，旧表头仍可识别，供应商缺项按行提示。导出含电话、邮箱、税号。
- 往来单位新增/编辑表单按当前 kind 联动：仅 supplier/both 显示供应商默认采购账期及自定义月结天数，customer 或未选择类型时隐藏且不校验其残留输入。保存纯客户时使用 manual/0，避免从供应商切回客户后沿用不适用的条款；未保存前切回供应商仍保留输入，不追改已有采购单。
- 月结＝每批实际合格收货日期的当月月底＋天数，不按下单日期、不按整单最后收货日，也不自动顺延工作日。cash＝合格收货日；隔离品合格入库才起算。receive/quality-accept 接受 received_date（缺省今天，不得晚于今天），存入不可变 StockMove；历史缺省日期仅在投影中回退为流水本地创建日。
- 继续一单一应付，不新增可编辑应付分账。payment_schedule 从原收货金额、原批次退货 supplier_credit 和净 Payment 计算，退货冲原批次，净付款按先到期顺序抵扣。未收货部分没有自动到期日；指定日期（manual）账期同样只对已合格收货净额在原期限到期；API due_date 为最近未结到期日，due_amount 为今天及之前到期金额，报表逾期只计今天之前的未结分批金额。数据库原 Entry.due_date 仅作为旧手工期限事实保留。
- manual 沿用独立 payment_due_date（留空兼容原交期）；自动账期不能同时填写指定付款日期。应付 API 的 agreed_payment_date 单独展示手工账期的约定日期，未合格收货时 due_date 为空、due_amount 为零，约定日期不产生付款额度。采购账期和 bank/cash/other 支付方式独立；到期投影不跳过对账或预付款核准，也不把未来到期付款一律禁止。
- 采购模板17列（末三列下单日期、备注、变更原因，均可空；变更原因下拉选采购物料、设计更改、客户更改、生产丢失/损坏，留空按备注识别；下单日期缺省导入当天，备注按物料行独立保存至 `PurchaseLine.remark`）：分组号、项目编号、供应商编码、采购账期、自定义月结天数、交期、付款到期日、说明、物料编码、数量、含税单价、明细交期、采购单号、超 BOM 采购原因、下单日期、备注、变更原因（兼容8/9/10/12/13/14/15/16列旧模板）；往来单位模板9列：往来单位、类型、联系人、电话、采购账期、自定义月结天数、地址、往来单位编码、邮箱（兼容5/7/8列旧模板）。同一采购分组的原号和供应商必须一致，各项目分单内条款必须一致，明细备注同组各行可独立填写。列表展示整单说明，明细、导出及导入模板支持明细备注，采购导入明细错误按实际文件行号与字段返回并标注错误表。列表、导出及对账快照保留条款，到期明细可在收付款页面查看。
- 采购应付返回 `prepaid_excess`（已付超过合格收货净额时大于0）；页面追加“视为预付”提示，仅作提示，不改变额度与对账方向。

## 模块页面布局

- 设置按用户管理、公司资料、编号规则、操作审计、管理员初始化、历史数据核查、我的账户分为独立页签；非管理员仅有我的账户。基础资料、库存、销售、采购、收付款使用同一页签组件：
  - 销售页分为「销售订单」「客户对账」两页签：`GET /api/business/sales/customer-reconciliation/`（`SALES_READERS` 权限，销售经理只看本人销售单，项目经理仅看本人销售及负责/参与项目，支持 `customer`/`project`/`search`/`only_unsettled`/`overdue`/`page`/`page_size` 与 `?file_format=csv|xlsx` 导出）只读投影已签约合同的交付进度、客户应收、已回款、待收/逾期与对账状态，不新建台账；财务与管理员可在客户对账中发起或确认客户应收对账。
  - 采购页分为「采购订单」「供应商月度对账」（仅 `PURCHASE_MONEY_READERS`：`admin`/`finance`/`manager`/`purchaser`/`purchase_manager` 可见，仓管不可见）：`GET /api/business/reconciliations/supplier-monthly/` 开放 `PURCHASE_MONEY_READERS` 查询与 `?file_format=csv|xlsx` 导出（仅项目经理角色及兼任仓管仍限于参与项目），`POST` 确认月度对账并生成付款授权仍严格限于 `FINANCE`（`admin`/`finance`），且以采购完成对账为前提：`POST …/supplier-monthly/check/`、`…/uncheck/` 仅限 `SUPPLIER_CHECKERS`（`admin`/`purchaser`/`purchase_manager`）；截至月末有已收货未收票金额时 `check` 的 `reason` 必填；未对账或对账后有变动（含发票作废）时确认返回 409，带 `settlement_month` 的单张或导入对账单在创建和确认时同样校验；采购单账期为月结（`payment_term` 非 `manual`/`cash`，款项字段 `monthly_settled`）时，不带 `settlement_month` 的普通结算对账创建和确认均返回 409，预付款核准与退款不受限；已有已确认的本月对账单时 `uncheck` 返回 409。登记时的未收票金额存 `SupplierStatement.uninvoiced`（迁移 `business.0061`，旧登记为空，继续有效）。
  - 同号分项目登记的 2 至 100 笔原收付款只按完整组关联。核对户名、账号、日期、方向、金额、原对账单及票号分段，在原服务内逐笔关联，整组失败回滚。已登记未匹配的来源不交给 AI 新增核销。
  - 财务与管理员查询 invoices/match 时，claim_review 按报销单分组只读列出原件、日期、金额、已识别销售方及项目核验通过、20 位完整号码双向唯一且核付成本与整组金额相等的原票。claim_issues 列出至少一张进项票已到但整组未核齐的报销及缺票号。旧单无明细只兼容原单票口径。按当前核付状态派生，不复制成本。conflict 提示历史采购或转费用冲突。提交中的同号报销暂停自动归单及智能转费用，短号同日同额只作复核提示。核付在事务内按票号复查已核付、已关联采购及已转公司费用的完整票号，不以进项票的单纯登记作为已入账依据。
  - invoices/match 与 invoices/ai-match 可返回仅财务和管理员可读的 funds。按全量未作废发票和已核实户名的有效银行流水双向计数，按进项支出、销项收入匹配同户名与原金额。余额复用银行核销和退回口径，多候选不指认流水。线索不提交模型，不作为收付结论。未冲销收付款明确包含完整票号（至少八位）、同单位同金额且唯一时可生成 source=payment 的待确认建议。确认时重验原账，不重复生成收付款。
  - invoices/match 与 invoices/ai-match 的未匹配明细含 category、action_hint、orders、available、gap。上限按当前账逐票计算，销项仅取单份合同，进项可按候选合计，不能跨发票累加。财务权限 GET invoices/match/?file_format=xlsx 只读导出规则未匹配全表，忽略未确认建议，不调用模型。
  - invoices/match 与 invoices/ai-match 返回分摊展示明细 parts 和预览摘要 preview。台账、聊天卡片和岗位助手确认时带回摘要，按当前财务权限、原票及分摊重新校验。AI 归属中的规则建议带 rule_check，来源发票、合同、节点或核对依据改变时整批停止。旧版不带摘要的手工操作仍校验方向、项目、类别、额度、已转费用及重复关联。
  - 发票存量巡检按单位和方向准备待确认清单，不追补历史收付款。聊天仅关联原单，不转费用，不付款。明确使用 AI 时只发送本批未命中规则且没有单号冲突的候选，模型前后重查账号。
  - 智能对账 ai-analyze 的可选 cursor 绑定本人、范围和项目，1 小时内用 next_cursor 继续。每批从当前权限重查，registered_review 为本批需核对原登记的来源数。网页与聊天只在财务确认后提交 AI 建议。同批多笔资金合计超过同一应收、付款对账单或费用余额时，相关建议 executable=false。apply-ai 对共享目标（含通过多单分摊间接共享）的记录使用同一事务，独立组可以分别成功。每日 AI 资金对账规则 fund_review 仅单独启用，history 默认关闭，每天至多一次 15 笔，只生成建议。聊天自动匹配卡按可完整展示的记录生成，预览中的 plan 核对目标与分摊明细。旧卡片未包含此项时需重新预览。
  - 财务助手自动核对已发生的银行与承兑联合收付，唯一方案生成一条整组待确认建议。核销前重验当前财务权限、来源和目标，整组事务提交。候选超限、多解、手动登记命中或人工撤销的不自动核销。旧版未确认预览需要刷新。
  - 收件目录的供应商对账单按可见项目、采购类别、月份及原 PO 或分单号逐笔比对。无类型的来信单表须有明确对账单标题、唯一供应商邮箱及可投递目录。表头部分可识别时，AI 仅补充未知表头的列索引，原值从文件读取。仅当启用自动登记且逐笔精确一致时，次月按 PO 批次走原采购复核。登记、发差异邮件前重验来件、权限及收退货。旧记录缺分单依据、已有交叉批次或撤销历史时均不重办。保存表格的列对应与原文摘要。差异外发和登记分别去重，补收货后仅在原表、分单范围和岗位复核通过且逐笔完全一致时接续办理，禁止重发旧差异。单一 PO 可由表头上方明确的唯一编号补齐，抬头冲突不自动办理。已批准的分单缺少当月收退货时，保存原批次的项目、分单、行、约定数量与单价指纹，整批等待，期间不发差异通知。补齐后次月起按原件和当前权限重验，指纹变化不自动办理。
  - 月度明细返回 `statement.checked_purchases` 和部分已对账状态。采购对账与财务确认可传 `purchases`（同供应商、同月同类别的 1 至 200 个采购单 ID）与明细 `expected_snapshot`，锁内重算所选合计并核对范围。迁移 `business.0084` 增加分单核对记录，历史整月对账继续有效。分批对账仅放行有效的已核对采购单，撤销仍按整月执行。
  - 供应商月度对账 GET（含打印、明细和 CSV/XLSX 导出）与 `…/supplier-monthly/compare/` 上传表单可传 `purchases=12,34`，仅省略时按整月。服务端按同一供应商、月份、类别和可见项目校验 1 至 200 个不重复的采购单 ID，重算所选合计、付款方式和收退货。上传整月表时按采购单号或原 PO 归属，跳过未选行，无法归属的行列入 `skipped` 并计入 `unresolved`，不参与合计。所选范围的只读结果不用于整月确认。
  - 收付款页分为「应收应付与费用」「付款与退款对账」（保留 `section=reconciliations` 参数）、「收付款流水」「银行流水与认领」（仅管理员/财务），不再重复放置供应商月度对账页签；旧链接 `/finance?section=monthly` 自动跳转至 `/purchases?section=monthly`。
- `GET/POST /api/business/module-purge/`（仅 `admin`）：管理员初始化页的**强制清空模块数据**入口，覆盖 9 个核心业务模块（`hr`/`sales`/`projects`/`bom`/`purchases`/`inventory`/`finance`/`items`/`partners`）及其归属附件。GET 支持 `?modules=...` 返回各模块实时全量记录数（含软删除历史）、按外键传递闭包展开的级联下游模块、风险提示及确认口令；POST 需 `Idempotency-Key`，严格校验 `modules`、`confirmed_modules`（必须等于服务端级联展开集合，否则 409）、`reason`、`confirm_text`（须等于“确认清空”）与当前管理员 `password`（回执使用加盐 HMAC，不保存明文），在 `core.actions.perform` 独占写锁内按子表先于父表顺序物理清空所选模块与级联模块（含必要的可空跨模块外键解绑，如单独清空项目时解除人力行政申请的项目关联），提交后删除磁盘附件，并永久写入 `module.purge` 审计记录；保留公司资料、员工账号、编号规则与计数器及全部审计日志。
- 人力行政页（`/erp/hr`）分为「我的假期与工资条」（全员 12 角色）、「企微考勤核对」、「假期额度」与「薪资核算」（后三项仅 `admin`/`hr_admin`/`finance`/授权总经理可见，非授权角色返回 `403`）：
  - 日常打卡、排班与请假/出差/外出/加班审批留在企业微信；历史 `HRRequest` 表与 `/api/business/hr-requests/` 保留前向兼容，不删表。
  - `GET /api/business/hr/my-overview/?year=YYYY`（全员）：返回本人年度年假总额/已休/剩余、调休期初+企微转入-已休=当前可用余额、本人近期企微考勤明细与本人**仅已发放 (`paid`)** 的月度工资条明细。
  - 企微月度考勤：
    - `POST /api/business/hr-attendance/fetch/` `{month}`（`admin`/`hr_admin`）：从企业微信打卡月报取已结束的月份，返回与 `preview/` 相同的结果和凭证，另有 `missing`（没取到的人和原因）；不写入，确认仍走 `confirm/`。
    - `GET /api/business/hr-attendance/`（支持 `?month=YYYY-MM&employee=&review_status=&search=&file_format=xlsx|csv`）、`GET /api/business/hr-attendance/template/?file_format=xlsx|csv`（标准模板下载）；
    - `POST /api/business/hr-attendance/preview/`（不落库，自动识别企业微信月度汇总原表或标准模板、匹配 ERP 账号并产出旷工/缺卡/年假超额/调休透支预警与签名令牌 `preview_token`）→ `POST /api/business/hr-attendance/confirm/`（`Idempotency-Key` 幂等入库）；
    - `POST /api/business/hr-attendance/{id}/resolve/`（人事核销异常并调整最终计扣/假勤/加班拆分）、`POST /api/business/hr-attendance/lock/`（待核销清零方可锁账）、`POST /api/business/hr-attendance/unlock/`（须填原因留审计，且当月工资表进入财务复核或已发放后拒绝解锁）。
    - `GET /api/business/time/attendance-compare/?month=YYYY-MM`（企微考勤 vs 项目已确认工时核对，只读）：列出全员月度出勤，与考勤底表同一读取岗位（`admin`/`hr_admin`/`finance`/授权总经理），普通项目经理 403；项目工时按全部项目汇总，不按查看人项目范围截断。
  - 假期额度：`GET /api/business/hr-quotas/?year=YYYY&file_format=xlsx|csv`、`POST /api/business/hr-quotas/annual/`（单人设置年假）、`POST /api/business/hr-quotas/batch-init/`（批量初始化未配置在职员工年假）、`POST /api/business/hr-quotas/comp-off-adjust/`（期初/增调/扣减调休小时，扣减严格防负）。
  - 薪资方案与月度算薪：
    - `GET/POST /api/business/hr-compensation/`（`admin`/`hr_admin`/`finance` 维护员工薪资基数、岗位津贴、固定补贴、绩效基数、出差日补、病假扣款比例、违纪单次扣款、社保公积金个人扣款，调薪记审计）；
    - `GET /api/business/hr-payroll/?month=YYYY-MM&file_format=xlsx|csv&mode=summary|pretax`（支持导出税前申报表供自然人电子税务局算税与导出工资总表）；
    - `POST /api/business/hr-payroll/generate/`（基于已锁定月度考勤底表，按「月计薪基数 ÷ 当月应出勤天数」折算日薪与时薪，自动计算 1.5x/2.0x/3.0x 加班费、出差补贴与考勤扣款，冻结为快照）；
    - `POST /api/business/hr-payroll/items/{id}/edit/`（草稿期由人事调整绩效/补发/考勤微调；待财务复核期由财务填个税/五险一金/扣款）、`POST /api/business/hr-payroll/import-tax/`（财务批量导入当月个税并重算实发）；
    - 三段职责分离审批：`submit/`（人事提交财务复核）→ `finance-confirm/`（财务复核确认，非管理员不可自审）→ `approve-pay/`（管理员/授权总经理批准并发放，非管理员不可自批，发放后锁定并开放个人工资条）；`reject/` 支持退回草稿，已发放的由管理员/授权总经理撤回更正，已与银行流水核销的返回 409。报销 `expense-claims/{id}/unpay/`（财务，reason 必填）冲销核付付款并取消所生成的费用，退回待核付；已匹配银行流水或票据的返回 409，启用 `boss_reversal` 时须总经理批准。
  - 工作台新增 `hr_attendance_pending`（`hr_admin`/`admin` 待核销/待锁账企微考勤）与 `hr_payroll_tasks`（按阶段推送给人事/财务/管理员与授权总经理）。
- 项目内任务/工时、BOM需求/明细、交付/售后、款项/流水分开显示；预算与预测、实际成本归入独立“成本与预算”入口，沿用原金额权限及业务投影。
- `query.section` 支持模块直达，合法选择按用户及页面保留在当前浏览器会话；无效或无权限的页签回到合法选择。工作台 `resource/focus` 仍可定位原单据，主动切换模块清除旧定位。
- 页签首次打开时加载，同组已打开模块保留列表状态；全局项目筛选仍作用于所属业务流水，共享库存不新增项目归属。

## ERP 版本检查与升级接口

- 左上角“版本与升级”仅管理员可见。`GET /api/core/upgrade/` 返回当前版本、执行器连接状态及最近升级任务；`?check=1` 检查固定官方仓库的最新正式版本，复用20分钟缓存，`&force=1` 强制刷新。返回 checked_at（Unix秒）、cached 和 release.published_at；网络失败返回可重试的 check_error、available=false，可附24小时内保留的上次发布信息，不将缓存展示为已是最新版。普通进度轮询不请求 GitHub。
- `POST /api/core/upgrade/` 接受 target、confirmed=true 和幂等键；后端重新校验管理员、最新版本、执行器及对应平台安装包 SHA256，事务内拒绝重复活动任务和降级。
- 升级版本信息在事务外获取，落库时在锁内重新验证当前管理员、活动任务、运行版本、执行器心跳及资产匹配；已完成请求凭据重放不依赖外网。ActionReceipt 长期保留，不按天数删除防重键；即使旧凭据重放也重新检查当前权限和账号启用状态。唯一约束冲突仅在数据库确认是重复记录时转换为中文409，其他数据库完整性错误保留真实错误用于排障。
- 默认 container 模式下载准备完成返回任务状态 ready、need_restart=true。`POST /api/core/upgrade/restart/` 接受 id、confirmed=true 和独立幂等键，重新校验管理员、同一执行器心跳、ready 状态和未变化的来源版本，事务内推进 restarting。执行器不得自行将 ready 推进 restarting；重复确认不重复执行。GET/job 响应统一包含 execution、need_restart，刷新页面可恢复待重启状态。
- `/api/core/upgrade/agent/` 仅接受执行器令牌，用于领取和报告任务；令牌不能访问业务数据接口。GET 状态增加 execution（container/host）；poll 同样携带 execution，与服务配置不匹配则拒绝。容器模式使用 Linux/native 包，认证由启动器派生并传给内部进程，不向网页返回。执行器身份绑定任务，丢失响应或进程中断不得重复执行升级。
- container 状态依次为 queued/downloading/ready/restarting/backing_up/installing/verifying/succeeded；兼容 host 不经过 ready/restarting，异常均为 failed。ready 仍是活动任务，不能并发准备其他版本，不停止当前业务或迁移。先校验发布包，管理员确认重启后停机备份，再前向迁移及检查目标版本健康；保留任务、审计和升级日志。迁移后失败不自动降级数据库。
- Docker 默认容器内更新：程序、独立 venv、备份和任务日志持久化到 runtime 卷；Supervisor 只控制容器内业务进程，无 docker.sock。包须声明 container_runtime=1 并携带匹配架构的离线 wheelhouse；先预备依赖，再停机备份、迁移、切换目录并验证运行版本。迁移阶段中断阻止重启旧代码。原生及显式 host 模式保留宿主机脚本；首次配置及恢复边界见 README 在线升级章节。

## 问题反馈模块已下线（2026-12-02）

- 原 `/api/core/feedback/` 与 `/api/core/feedback/settings/` 接口、顶栏“反馈问题”入口与“问题反馈”页面已删除，私有反馈仓库同时停用。迁移 `core.0014_remove_feedback` 删除 `lean_feedback` 表与 `Company.feedback_token`；历史审计中的 `feedback.*` 记录保留。

## 审计整改补充（2026-09-25，优先于上述旧描述）

- 经营报表：已取消项目合同额计 0；`sales/` 序列化增加只读 `project_status`，列表对已签约且项目已取消的销售单标注“项目已取消”。
- 采购与 BOM：`purchases/` 新建及草稿 `edit/` 关联 `bom_line` 时，除物料总量外还按该 BOM 行校验：本次数量加上该行其他未完成在途不超过该行用量，不能借用同物料其他单元的数量。`demand/` 对历史数据中挂超单行的在途，把超出部分作为同物料共享在途分摊，不再丢弃。
- 采购账期：manual 账期的 payment_schedule、due_amount、状态、报表逾期、工作台待结算和关注视图只计已合格收货净额；未收货部分仍计入待付款余额和在途承诺，但不到期。
- 物料：已被 BOM、采购或库存引用（含历史）的物料，不能改写已有的 unit/specification/drawing_number/drawing_revision（大小写不同视为同值），原为空的可以补填；需要不同单位、规格或图档时新建编码。
- 项目编辑：`projects/{id}/edit/` 审计记录所有可编辑字段的变更前后值（name/customer/manager/members/requirements/due_date/equipment_quantity/warranty_months），仅把本次有权变更的 name/customer/requirements/equipment_quantity/warranty_months 同步到关联销售单（审计 `sale_synced`）。项目管理者可读合同交期 `contract_due_date`，独立编辑项目启动日期和计划交期，不进入销售合同变更记录，也不变更任务、收款日期。
- `sales/{id}/delay/` 按销售单合同交期计算变化天数，不覆盖项目计划交期。仅明确传 `shift_tasks=true` 才移动未完成任务。收款节点按原合同调整规则办理。
- 日期：`entries/{id}/pay/`、`refund/` 及 `bank-records/` 的 date 不得晚于今天；`payments/{id}/reverse/` 的 date 不得晚于今天，也不得早于原收付款日期。
- 领料：`stocks/issue/` 增加可选 `confirm_shared`（布尔）。本次领料后全库存低于其他执行中/交付中项目“已到货、未领用、仍在其 BOM 需求内”的数量时返回 409 并列出项目；确认挪用后放行，审计记录 `shared_from`。库存仍不预留。
- 售后：`projects/{id}/service/` 增加可选 `free_reason`，见上文售后条款。
- 采购质保：采购单增加 `warranty_months`（1–120，默认 12），新建及草稿修改可设；`warranty/` 按收货日加该月数计算质保截止并返回 `warranty_months`；`contract-preview/` 返回 `warranty_months`，质保条款按该月数生成，已归档版本快照不变。
- 库位：库位统一全半角并合并多余空白。`receive/`、`quality-accept/` 增加可选 `new_location`（布尔），首次使用除“主仓”外的新库位必须为 true；`stocks/opening/` 由管理员在上线时建立库位，不需确认。`stocks/locations/` GET 返回已用库位列表，供表单候选。
- 操作审计：`/api/core/audit/` 返回 `actor_name`，支持 `actor`、`operation`、`resource`、`date_from`、`date_to`（本地日期）筛选及 `search`（操作、对象、操作人账号或姓名）。
- 单据时间线 `/api/core/audit/timeline/`、评论与 @提醒（`core/timeline.py`、`core/preferences.py`）：能否查看单据统一由 `business/api/resources.py` 判断，直接复用该单据详情接口的岗位、项目与本人范围（无详情视图的单据复用其列表服务函数），看不到详情返回 403，不能评论，也不能被 @；未登记的单据类型只有管理员可看。金额按单据所属项目与详情同一口径判断，看不到金额时 detail 只保留白名单内的说明性字段（原因、状态、日期、数量、关联单号等），before/after 等嵌套内容逐层过滤，数值型的前后值一并去掉。
- 部署：Docker 与原生安装的 nginx 在 server 级和 `/erp/index.html` location 同时下发 X-Frame-Options、X-Content-Type-Options、Referrer-Policy 与 Content-Security-Policy（仅同源脚本、禁止被嵌入）。

### 项目专业主管与站内提醒

- `POST projects/{id}/task-supervisors/`：supervisors（固定mechanical/electrical/purchasing/production/delivery键到用户ID）、expected_revision、reason。仅原项目管理权限可设置，启用项目成员/负责人可选；空值清除并回落项目经理。设置与任务动作均持项目锁，校验版本并保留前后审计；不增设角色/工作流。更改成员时不能移除尚在专业设置中的主管。停用主管不可操作，项目经理可代办或调整。
- 任务增加discipline、discipline_label、supervisor、supervisor_name、can_confirm、can_record_time。创建/模板可选择专业；旧导入格式保持兼容，按阶段及固定节点推断，需变更时重新分配。历史任务迁移推断专业，保留已登记日期/工时，不补造历史提醒。默认设计→机械，采购→采购，装配/安装/售后→生产，调试→电气，发货/现场/验收→交付；电气BOM、接线、现场调试→电气，整改→生产。
- 新建（含模板、导入、交付/售后派生）、重新分配/重开/取消、专业主管变更，在同一事务向负责主管写TaskNotice；幂等回放不重复创建，失败回滚。主管变更通知受影响未完成任务，经理更换时通知代管任务。
- `GET task-notices/?unread=true|false` 返回当前收件人且仍可访问项目的提醒，分页与unread_count；默认未读。`POST task-notices/{id}/read/` 空body、幂等键，记录read_at并审计；不改变任务状态。任务软删除后提醒不再展示，提醒不阻碍误建任务软删除。
- 工作台`supervised_tasks`为当前主管负责的未完成任务；`tasks/?supervisor=用户ID`沿用项目可见范围过滤。工作台显示未读提醒、查看全部及直接定位任务，页面每分钟及重新聚焦刷新，不发送外部消息。确认与代录每次重验当前专业归属，包括幂等回放及导入确认；更换主管立即撤销旧主管的该项权限。
- `tasks/?project_open=true|false` 只取/排除项目处于执行中、交付中、已验收的任务（与 can_confirm 的项目状态口径一致），主管代录工时入口按 `supervisor` 加该条件取任务判断；`tasks/?kind__in=assembly,test,install,service` 按多类任务筛选，工作台“生产与售后派工”进入任务清单时使用，原单值 kind 筛选不变。

## 单据流、计划与财务接口（2026-12-03）

- 关联单据（`services/doc_flow.py`，无迁移）：`purchases/{id}/flow/` 与 `sales/{id}/flow/` GET 返回 `{title, current, upstream:[{key,title,nodes}], downstream:[...]}`，node 含 label/code/status/date/amount/note/link。采购上游 project、sale（仅 MONEY_READERS）、bom；下游 receipts（`StockMove.purchase_line__purchase`）、contracts，以及 PURCHASE_MONEY_READERS 可见的 entries/payments/invoices/reconciliations。销售下游 project、amendments、deliveries，MONEY_READERS 另有应收款项分组、purchases、issue_slips。无金额权限时 amount 为 null；只读，不另存关联。
- 采购周期（business 0046，仅 AddField）：`Item.lead_days` 0–365，物料接口可写。`projects/{id}/demand/` 每行加 `lead_days`、`order_by`（required_date − lead_days）、`order_urgency`（无缺料或无日期为空；已过 overdue；7 天内 soon；否则 ok）。
- 进度与成本表现（`services/performance.py`，无迁移）：`projects/{id}/cost-analysis/` 增加 `performance`：completion（按 design 15/purchase 30/assembly 25/test 15/shipping 5/site 10 权重、只计有任务的阶段，site 含 install/acceptance）、stages、earned_value、actual_cost、cpi、eac_by_efficiency、eac_manual、contract_amount、projected_margin、margin_basis（manual/efficiency）、warnings（CPI < 0.9、推算超预算、预计亏损）。
- 库存收发存（`services/stock_summary.py`，无迁移）：`stock-summary/` GET start/end（默认本月，最长 3 年）/search/file_format。WAREHOUSE、库存成本读者和经理可读；金额只对 `can_read_stock_value` 返回。业务日取 `received_date`，没有时取创建日；transfer 不计收发，其余按数量符号分收入、发出，仅金额的流水按金额符号计。返回 rows（期初/收入/发出/期末数量与金额、in_detail/out_detail）、totals、flows、balanced、checks.mismatched（全部流水累计与 Stock 结存不一致的物料数）。
- 凭证导出（`services/vouchers.py`，core 0015 仅 AddField `Company.voucher_accounts`）：`vouchers/` GET start/end（最长 1 年）/file_format，汇总全公司款项、不按项目拆分，只给财务、管理员和获授权的总经理（`reports_allowed`）读取，普通项目经理 403，导出走 ExportThrottle。规则：收付款、收货（Dr 1403 / Cr 2202）、采购退货与收货冲销（Dr 2202 按 supplier_credit、Cr 1403 按库存金额，差额进 4001）、领料退料报废返工（4001 ↔ 1403）、委外（1408 ↔ 1403）、盘点（1901 ↔ 1403）、销项发票（Dr 1122 价税合计 / Cr 5001 与 22210102）、公司费用（Dr 5602 / Cr 1002）。同一领料单、同一采购当日收货、同一项目同类当日流水合并一张；同科目同辅助核算合并分录。`vouchers/accounts/` GET（与凭证同一范围）/ POST `{accounts:[{key,code,name}]}`（FINANCE），只保存与默认不同的值，审计 `company.voucher_accounts`。

## 采购管控与询价（2026-12-03）

- 迁移：business 0047（Project.unit_budgets、PurchaseOrder.first_approved_by/first_approved_at，新表 lean_price_agreement、lean_inquiry、lean_inquiry_line、lean_inquiry_quote）与 core 0016（Company.procurement_rules），均为纯结构变更。新表登记在模块清理 purchases。
- 规则（`services/procurement_rules.py`）：`procurement-rules/` GET（PURCHASERS | MONEY_READERS）/ POST（ADMIN）{second_approval_amount|null, invoice_match: off/warn/block, invoice_tolerance, reserve_lead_days 0–365}，审计 `company.procurement_rules`。
- 资金管控（v1.8.79，business 0051/0052，纯结构）：
  - 审付分离：`procurement-rules/` 增 `payment_separation_amount`（默认 50000.00，null 关闭）。金额达到时，采购单批准人（`first_approved_by` 与 `purchase.approve`/`purchase.approve_over_budget` 审计人）不能手工登记该采购应付付款（银行流水分配不拦截），报销单 `approver` 不能核付，返回 409。
  - 期初余额：`BankAccount.opening_balance/opening_date` 成对填写或成对清空。`bank_accounts.projected_balances()` = 期初 + 余额日期之后的未作废流水；`cashflow-forecast` 返回 `opening_cash{amount|null, as_of, accounts, missing}`，前端仅在未手改时带入。
  - 代缴核销：`BankMatch.payroll_part`（''=实发、social_security、housing_fund、income_tax，非空须有 payroll_period）。`match-payroll` 接受 `part`，按单位加个人合计限额。`hr-payroll/?scope=paid` 返回 `remittances`。`procurement-rules/` 增 `remittance_keywords{part: [词]}`。`bank_suggest` 在出账流水关键词命中、金额等于唯一已发工资表该部分待核销额时给 `action: payroll` 建议，确认走 `match_payroll`。
- 二级审批：采购合计 ≥ second_approval_amount 且尚无一级审批时，`approve` 只记录 first_approved_by/at（审计 `purchase.approve_first`），状态仍 submitted；终审须 MANAGERS，且不同于一级审批人（ADMIN 例外须 reason）。`submit` 清空一级审批。序列化器返回 first_approved_by_name/first_approved_at，can_approve 按上述规则。`budget-check` 增加 second_approval_amount、agreement_overruns。
- 协议价：`price-agreements/` GET（PURCHASE_MONEY_READERS，?supplier/item/active/search）/ POST（PURCHASE_APPROVERS），同供应商同物料有效期不可重叠（409）；`price-agreements/{id}/remove/` POST {reason}。`items/{id}/price-history/` 增加 agreements。批准采购时明细单价高于同供应商有效协议价且未填 reason → 409。
- 承兑汇票匹配（`services/bill_suggest.py`，规则复用 `bank_suggest.by_partner`）：`acceptance-bills/suggestions/?ids=`、`acceptance-bills/confirm-suggestions/` POST `{ids, reason?}`、`acceptance-bills/auto-apply/` GET（`?project=` 预览可自动核销的确定票据与疑点项）/ POST `{ids?, project?, reason?}`（立即自动核销 `sure=True` 票据，跳过人工撤销与疑点项）、列表 `state=suggested`，口径同银行流水；登记和导入后自动标唯一项目，审计 `bill.auto_project`。
- 银行流水自动匹配（`services/bank_suggest.py`）：除既有已登记收付款、代缴、单笔应收与应付对账单组合外，扩展支持本公司精确账号/公司户名内部账户互转（`internal_transfer`）、已发工资表实发工资代发（`payroll` `part=''`）、公司运营费用（`company_expense`）、非往来单位明确银行手续费/结息（`non_operating`）、同一项目多笔未结应收汇总回款（`allocate_multi`）及同一原 PO 对账单汇总；`bank-records/auto-apply/` GET（`?project=` 预览）/ POST `{ids?, project?, reason?}`（FINANCE）立即自动入账所有 `sure=True` 确定流水，跳过人工解除匹配/互转、收件目录疑点项及供应商收款账号差异项，财务助手同步覆盖银行流水与承兑汇票自动入账。
- 发票关联单据（`services/invoice_matching.py`）：`invoices/match/`（FINANCE）GET 返回 `{results, unmatched}` 匹配建议；POST `{links:[{invoice, sale|purchase, entry?}]}` 整批关联或更换，操作名 `invoice.link`，审计含原关联；`unmatched` 带 `reason`。进项发票按 `monthly.confirmed_uninvoiced`（各月已对账未开票金额）分到采购单，月结采购单未对账的不自动关联。登记进项发票未指定单据时，与登记同一事务内自动关联，响应加 `auto_linked`（依据）或 `link_hint`（没关联的原因）；关联失败不影响登记。
- 税务原表导入（`services/tax_invoices.py`，无迁移）：`invoices/import-file/` 识别税务系统「全量发票查询导出结果」并转为标准导入行，响应加 `source_notice`；不能登记的行列入 `duplicate_rows`（kind=skip）且不进入凭据的 records。invoices 纳入 `ROW_DEDUP`。XLSX 导出附「发票基础信息」页。
- 发票校验：对账快照增加 invoice_match（ordered/received/invoiced/paid/tolerance/warnings/limit，不参与快照一致性比较）；block 模式下 settlement 的 eligible 不超过 已开票（direction=input、未作废、挂款项或采购单）+ 容差 − 已付。
- 长周期件预留：领料与采购退货占用其他项目到货（shared 非空）时，物料 lead_days ≥ reserve_lead_days 且操作人不属 PURCHASE_APPROVERS → 403。批量领料整单只读一次规则和采购周期。
- 供应商评分（`services/supplier_score.py`）：`supplier-scorecard/` GET ?months=1–36（PURCHASE_MONEY_READERS）。
- 询价（`services/inquiries.py`）：`inquiries/` GET/POST，`inquiries/{id}/` GET 比价表，`inquiries/{id}/quote|award|cancel/` POST。读 PURCHASE_MONEY_READERS（按项目范围），写 PURCHASERS。定标在同一事务内调用 `supply.build_purchase` 生成采购草稿，非最低价须 reason，审计 `inquiry.award` 留比价摘要。
- 单元预算（`services/unit_budgets.py`）：`projects/{id}/unit-budgets/` GET（MONEY_READERS | PURCHASERS）/ POST（MANAGERS）{budgets:{单元:金额}, expected, reason?}；合计不得超过材料预算；不占用 budget_revision、不记为预算调整人，审计 `project.unit_budget`。

## 网页数据备份与恢复（v1.8.80）

- 迁移：core 0018（新表 lean_backup_job、Company.backup_settings），纯结构变更。
- 服务端 `apps/core/backups.py`（仅 ADMIN）：
  - `GET/POST backups/`：状态与立即备份。
  - `POST backups/settings/`：{daily, hour 0–23, keep 1–60}，默认 {true, 2, 7}。
  - `POST backups/restore/`：{archive, password, confirm:「恢复」}。备份版本须 ≤ 当前版本；有恢复任务时不能发起或重启升级。
  - `POST backups/<name>/`：生成 5 分钟有效的签名下载链接。`DELETE backups/<name>/`：删除备份文件。
- 执行器协议：
  - `poll` 带 `capabilities`（backup、restore），只有声明了的执行器才开放网页按钮。
  - `backup_poll`（含 busy）领取任务；执行器空闲而任务仍在进行，视为中断，任务标记失败。每日自动备份也在这里按时补建，每天最多一次。
  - `backup_report` 上报结果。
- 执行器 `scripts/container_backup.py` 与 `ContainerRunner`：
  - 备份包是 tar，依次为 manifest.json、database.dump（pg_dump -Fc）、uploads/。
  - 备份为热备份，在独立线程中执行。
  - 恢复在停机下进行：先生成 pre_restore 备份，再重建 public schema、pg_restore，换入附件，然后 migrate 和 init_system，最后由 `manage.py record_restore` 直接写库登记结果。
  - 失败或中断时，用 pre_restore 备份换回；换回也失败则进入 blocked。
  - `maintenance.json` 的 phase=restore 期间，`container_runtime` 不迁移、不启动 Daphne。

## 收件目录、AI 识别与收款账号核实（2026-12-22）

| 接口 | 说明 |
| --- | --- |
| `POST /api/business/inbox/sort/` | 每次只分拣一份 file。仅在 use_ai=1 且本地无结论、模型设置允许时调用模型。返回当前账号可投递的目录及版本、依据、摘要或可见重复文件编号，不收件、不入账。网页正式投递携带 revision，在锁内重验目录版本和权限。 |
| `GET/POST /api/business/inbox/folders/`，`PATCH …/{id}/` | 目录与待处理数量；新建、修改仅管理员。`mail_from`：银行流水、承兑汇票和发票目录自动收附件的发件邮箱，须同时填 `drop_user`；收下的文件带 `mailed_from`，不受 `auto_post` 影响，须人点入账 |
| `POST /api/business/inbox/folders/{id}/upload/` | 一次一份文件，返回处理结果。承兑目录 `flow=bills` 沿用财务与管理员权限，自动登记仅适用于本方账号已启用、所填机构名称一致且有明确签收证据的银行原表，邮件与聊天须确认。待导入文件带 `review_id`，process 提交 `post=true` 和对应 `review_id` 后重验原件及台账，拒绝作废或重叠子票，后续核销复用财务助手；`more` 为真时带 `since` 继续调用 `process` |
| `GET /api/business/inbox/files/{id}/statement/` | 传 supplier、month、kind、snapshot，按当前账号和原件返回当批 purchases 及 comparison，只读。待补流水返回 waiting 缺流水单数及 orders 总单数，缺原始列对应或无可用分单的旧文件返回 manual，已知范围变化拒绝回退整月。 |
| `POST /api/business/inbox/claims/` | files 指定同目录本人待处理票据。只传 files 返回核对预览，再传 review_id、title、project（公司费用传 null）和幂等键提交。锁内重验目录、票号、税号及原件，复用报销申请和附件接口，失败整批回滚。 |
| `GET /api/business/inbox/files/`、`entries/` | 文件及逐行去向；`entries` 默认只列要人处理的，`view=all` 列全部 |
| `POST /api/business/inbox/files/{id}/process\|revert\|remove/` | `process` 可带 `post`、`account`、`gap_reason`、`mapping`；`revert` 必填 `reason` |
| `POST /api/business/inbox/entries/dismiss/` | `{ids, reason}` 标为不用处理，`undo` 恢复 |
| `GET/POST /api/core/ai/settings/`，`POST …/models/`、`…/test/` | 仅管理员；密钥只写不读，换服务商或地址须重新填写 |
| `GET /api/business/partner-bank-changes/`，`POST …/{id}/confirm\|reject\|cancel/` | 确认、驳回仅限另一位财务或管理员并必填 `note`；撤回仅限登记人 |
| `GET/POST /api/business/purchases/read-delivery/` | 仓库识别 Excel、CSV、图片或文档送货单。明示原 PO 或分单号时只找对应采购单，返回建议数量和没对上的行。单号不明、数量超限或有识别疑点不提供跨单合并。不写入、不含价格，仍经 `receive` 收货 |
| `POST /api/business/expense-claims/read-ticket/` | 识别报销票据，返回逐张内容、提示、权限范围内的重复报销单号和签名的 `token`；不写入。创建报销单时用 `ticket_tokens` 原样交回，号码存入 `ticket_numbers`，原件摘要和逐票日期、金额、销售方由服务端从签名结果写入 `ticket_items`。小额自动审核须核实原件和已有进项票，其他岗位不返回票据原件摘要 |
| `GET/POST /api/business/sales/read-contract/` | 识别签署的合同，返回收款节点、对应销售单和不一致之处；不写入，仍经 `sign` 签约 |
| `GET/POST /api/business/ask/` | `{question, previous?}`；AI 只返回查询条件，由程序按提问人权限取数计算，返回条件、表格和合计；只读 |
| `GET/POST /api/business/inquiries/{id}/read-quote/` | 识别供应商报价单，返回可预填的含税单价、原值和提示；不写入，仍经 `quote` 保存 |
| `GET/POST /api/business/reconciliations/supplier-monthly/compare/` | 供应商对账单与当月收退货比对，只列差异；只读 |
| `GET/POST /api/business/purchases/read-reply/` | 识别供应商回复的交期，返回对应明细；不写入，仍经原跟进动作保存 |
| `GET /api/business/items/duplicates/`，`GET/POST …/items/judge-similar/`，`POST …/items/{id}/read-title-block/` | 疑似重复物料；请 AI 判断拿不准的（只发名称、规格、品牌）；识别图纸标题栏。均不写入 |
| `GET/POST /api/business/field-notes/` | 现场速记拆成预填卡片；保存走任务、整改项、工时草稿原接口 |
| `GET/POST /api/business/sales/{id}/read-requirements/`，`GET …/similar-projects/` | 整理客户技术要求；按关键词找本人可见的类似项目，看不到的金额不返回 |
| `GET/POST /api/business/reports/weekly/` | `scope=business\|project`；`GET` 为程序稿，`POST` 请 AI 润色（须 `report_polish` 已打开） |
| `GET /api/business/agents/suggestions/`，`POST …/{id}/confirm\|done\|dismiss/`，`POST …/agents/check/` | 岗位助手建议，本人名下的和同岗位共用的（`shared`）；`items` 是要人处理的（`blocked` 为没办成的原因），`recent` 是最近 7 天自动办的；`confirm` 带 `digest`，按现状重查后走原业务服务 |
| `GET/POST /api/core/mail/settings/`，`POST …/test/` | 仅管理员；公司邮箱：发信只允许 SSL 或 STARTTLS，授权码加密且不回显，换服务器或邮箱须重填；测试邮件只发给自己；`receive`、`imap_host`、`imap_port` 为收信，只用 SSL |
| `GET /api/business/mail/`，`POST …/fetch/`、`…/{id}/done\|file/`，`GET …/{id}/attachments/{n}/` | 来信（管理员、总经理、采购、销售经理）；`handled=1` 列已处理的；`file` 带 `{folder, attachment}` 把附件放进收件目录 |
| `GET /api/core/ai/usage/` | 仅管理员；按月的 AI 用量和费用 |
| `GET /api/business/agents/settings/`，`POST …/settings/{name}/` | 仅管理员；`{enabled, auto}`，不指定负责人（`people` 为同岗位的人，`owner_name` 为兜底的人，`gap` 为没人看得到的单据，均只读）；`POST …/agents/settings/` 传 `{}` 一键启用，返回 `enabled`、`skipped`；另看运行情况和采用数量，看不到建议内容 |
| `GET /api/business/auto-rules/`，`POST …/auto-rules/{name}/` | 仅管理员；自动办理规则（`purchase`、`reply`、`mail_file`、`quote`、`claim`、`time`、`statement`、`invoice`、`invoice_filing`、`plan`、`delay`、`stock`、`weekly`）：`{enabled, actor, options}`；`gaps` 列出还缺的配置和资料 |
| `GET/POST /api/core/wecom/bot/` | 仅管理员；聊天助手 `{enabled, bot_id, secret, reports}`，`reports` 为自动发报表，默认关，密钥加密保存不回显，换机器人须重填；另返回连接状态和未绑定企业微信的人 |
| `GET /api/business/assistant/`，`POST …/open\|say\|press/` | 网页上的助手对话，在职账号；只返回本人的对话和卡片，`say` 须带 `Idempotency-Key` |
| 网页助手和企业微信单聊的多步分析 | 主模型 DeepSeek 使用 `business-tools` 只读工具，沿用本人字段、项目和单据范围。工具参数按白名单验证，模型不直接返回业务事实或执行写操作。仅同渠道短期延续问题和可见项目顺序，明细不在历史重放。资金和项目提醒沿用岗位助手开关，点击重新查询 |
| `auxiliary-purchases/` GET、POST，`allocation/`、`cancel/`、`export/`、`import-*` | 生产辅料：PURCHASERS 登记、导入、作废，PURCHASE_MONEY_READERS 查看；按月照各项目 MATERIAL_KINDS 净额分摊，实时计算不落库，计入 `cost` 的 `auxiliary` 和 `total`，不产生应付和库存 |
| `POST …/assistant/fill/` | 从一句话里摘出表单各栏的内容，只返回给本人，不保存；网页据此打开原有表单，由本人提交 |
| `POST …/assistant/terms/`、`…/terms/<id>/delete/` | 记住公司叫法指哪个项目、物料或单位（在职账号，只能指向自己看得到的）；删除限管理员 |
| `GET/POST /api/business/assistant/skills/`，`POST …/{id}/`，`POST …/{id}/delete/`，`POST …/draft/` | 技能人人可读（只列本岗位可用的）；增删改和 AI 整理草稿仅管理员，修改须带 `updated_at`；`unanswered` 只给管理员，不含提问人 |
| `GET/POST /api/business/chat/bindings/` | 仅管理员；给机器人发过话还没绑定的本公司账号，`{account, user}` 绑定到还没有绑定的在职用户 |
| `GET /api/business/auto-records/` | 最近 7 天自动办的和留给人的；本人看以自己名义办的和指明本人处理的，管理员看全部；`proposal` 为建议的改动 |
| `POST /api/business/auto-records/{id}/apply/` | 照建议改期或采用补货参数，按点的人本人的权限逐项办理，有一项变过则整次不改（409） |
| `POST /api/business/partners/emails/` | `{rows}`，每行“名称或编码、邮箱”，按往来单位写权限匹配，有一行不对则全部不保存 |
| `POST /api/business/hr-payroll/import-tax/preview/` | 财务预览个税文件（`month`、`run_type`、`file`，可带 `mapping`），返回 `token`；`import-tax` 凭 `token` 确认，仍接受标准格式文件 |

各导入预览接口（含承兑汇票、考勤、个税）可带 `mapping`（JSON：`sheet`、`header_row`、`columns`、`defaults`），响应的 `recognized` 说明列对应关系及由谁认出。确认过的对应关系存于 `lean_import_layout`，只含表头，不含业务数据，清空业务模块时保留。

工作台 GET /api/business/agents/suggestions/?review=1 和只读分析工具 erp_review 按当前账号返回可查数据集、各列表记录数（派生分析为 null）和岗位巡检摘要，复用现行规则检查存量，不触发执行。财务助手对未关联发票只提醒复核，不追溯执行历史审批或付款。自动收件重新校验来源和投递人，目录关闭自动入账、停用或来自邮件的流水不参与后台自动入账。重复上传请求不能重新办理已完成或已撤销的文件。管理员可查看目录来源状态、自动办理受阻数与每次分析的结果分类。

岗位助手没有自己的权限：每件事归单据的主人，没有归属的同岗位共用；以他的数据范围查询，办理时以他本人的账号重新授权并走原业务服务，每件事独立成败。对外消息在事务提交后发送，先认领再发，结果不确定的不重发。只有已发生的银行收付可以自动入账，条件与收件目录的确定匹配相同。应用进程内的后台巡查每 5 分钟一轮：收服务器文件夹、收信，并在工作日 8:30 后运行当天还没运行的助手；`BACKGROUND_TASKS=0` 关闭。也可按日幂等地运行 `python manage.py run_agents`。

自动办理规则（`services/autopilot`）以管理员指定的人的账号调用原业务服务，权限、预算、状态和锁账照常校验；申请人不得是批准人，管理员也没有例外。规则在后台巡查里于岗位助手之后运行，每件事独立事务，结果记入 `lean_auto_record`：`done=false` 为留给人的原因，条件变化后重新判断；读来信和报价单的每封每份只判断一次。默认只处理 `since`（启用或换人的时间）以后的内容。管理员可单独启用 `invoice_filing`，选项 `history`、`assist`、`grouped`、`monthly` 和 `settled` 独立且默认关闭。history 包含旧的未关联原票，assist 允许每日最多一次模型分析并出具须财务确认的发票卡。grouped 允许明确指向同一单据、合计等于可开收票余额的 2 至 30 张原票整组关联。按单据重查全部待关联票及每张原票摘要，范围不全、跨单冲突、额度变化或锁账则不办理，任一失败整组回滚。启用归单期间接管催票规则的关联步骤，不改变发信开关。`GET auto-rules/?preview=invoice_filing` 仅管理员只读试算全部原票，返回总数、符合条件数和至多 30 张样本，不调用模型。试算带 `grouped=1` 时还按同单多票规则计算并返回符合条件的组数 `batches`。试算带 `monthly=1` 返回 by_month 张数。完整年月的进项票按已复核月度对账逐 PO 核对净收货、当前份额与项目范围，锁内重验复核版本和同账期、同 PO 的其他待关联票。不按开票日期推断年份，不按月度累计余额跨期拼票。导入及催票流程不得代替该开关办理。试算带 `settled=1` 时额外返回符合凭证追溯条件的张数 `verified`。仅空备注且 20 位数电票号在银行摘要或收付款说明、参考号有明确标签，单位、方向、金额与原单均一致，开票日和两笔资金日期各相差不超过 90 天，唯一有效全额核销对应唯一原应收节点或应付且余额合规，方可按此途径补关联。锁内重查核销和单据，不新增收付款或费用。自动关联、导入和采购复核遇到同额流水已关联费用或原收付款指向别单时暂停归单。唯一同额流水部分或多笔分配至有效收付款时，财务待核清单返回 funds.distributions 与 applied，Excel 按笔附页。网页和企业微信只读追溯。排除冲销、取消和失效记录，保留原款项已有票提示。此类待核票不自动归单、转费用或发给模型。进项票备注中未匹配的数字型 PO 不回退按金额猜单，不交模型推测或转费用。财务待核行返回 missing_pos 和 po_status，按供应商与票面编号分组，Excel 另附「采购单号待查」。已登记未归单的此类历史收件按原票现状提示待核，不修改历史记录。规则发邮件和企业微信先在 `lean_auto_record` 认领（`data.sending`）再发，结果不确定的不重发；邮件编号存 `data.message_id`，回信据此认出。付款、改收款账号、选供应商、签约、收发货和验收不得做成规则。报销单的 `ticket_total`、`ticket_clean` 来自识别时的服务端签名，不接受报销人填写。

企业微信聊天助手（`apps/core/wecom_bot.py`、`services/chat`）由应用进程主动建立长连接，多进程用数据库锁保证只连一个，`BACKGROUND_TASKS=0` 关闭。消息按 `msgid` 只收一次，发信人须唯一对应在职账号；群聊和外部企业的人不处理。每张卡片是 `lean_chat_item` 的一行，点按钮以本人账号调用原业务服务，重新授权并校验状态，幂等键由卡片编号、轮次和按钮生成；审批类卡片记下单据的 `updated_at`，变过则拒绝。AI 只把话拆成原文片段，程序核对片段确实出自原话再换算日期和数量；没有本人点按钮不写业务数据。付款、改收款账号、工资、签约和验收不得做成卡片。发货卡片出卡前在回滚的事务里按 `execution.ship` 试办一遍，卡片记下已发批次数，变过则拒绝；BOM 卡片保存预览凭据，一天内有效，导入时整批重新校验；盘点表须每行填实盘数，漏填不当作与账面一致，过账卡片只发给提交人以外的总经理和仓管；报价金额只取本人原话。定标卡片只发给建询价单的采购，记下报价指纹，变过则拒绝，选非最低价须回复原因，定标成功后在另一事务提交审批，提交不了留草稿；交期卡片记下每行原交期，变过则拒绝；关闭整改前先锁项目再确认仍未关闭；退料按本项目领料流水退回原库位；改收货信息只认写明了名称的内容，认不出整句退回。

聊天助手的“问数据”只给模型提供本人可查询的数据集及字段。快捷查询锁定选定数据集，模型只返回查询条件，结果从本人有权访问的接口或服务计算。账号停用、改绑和权限变化时拒绝继续，禁用字段、超范围数据集、模型自填的标题或拒绝原因不作为业务结论。AI 消息可随最终回复附带一张本次生成的本人卡片，避免再主动推送同一张。

企业微信单聊的岗位帮助、本人角色和待办清单使用模板卡片，导航不产生审批记录。角色和兼岗按当前账号直接读取。待办来自本人的开放业务卡片，排除纯通知；发送、刷新、打开时复核适用的岗位、归属和单据状态。首次点击欢迎卡片可建立联系记录。列表打开的业务操作沿用原卡编号、轮次和按钮，旧轮次、其他账号与群聊不能代办。

聊天助手的 `why/undo` 和“全部批准”先由程序识别（`chat/diagnose.py`、`chat/fixes.py`、`chat/batch.py`），说得明白的不经过 AI。诊断只读，复用 `readiness`、`unapprove.check`、审批进度，按本人项目和采购类别范围，不返回金额；撤销调用 `delivery_corrections`；一起批准调用 `batch_approval.approve`，每张卡片最多 30 张，不含 blocked 和 warnings。`chat/signed.py` 识别客户签收单（AI 用途 `signed-receipt`），对上代采购未到货明细后由本人确认，原件存为项目 delivery 附件，调用 `ship` 的 `mode=direct`。带遗留发货卡片 `shipopen` 由本人回复原因和期限后提交 `open_items`。

网页助手（`services/chat/web.py`）与企业微信共用同一套理解、卡片和办理。使用手册随后端打包在 `apps/business/help`，由 `scripts/ci/help_pages.py` 从 `docs` 复制，改了文档要重新运行，checks 阶段会核对。内置技能写在 `services/chat/catalog.py`，只写用途、说法和引用的手册章节，步骤不另写；只被别的岗位的技能引用的章节不给查，也不发给 AI；公司技能存 `lean_assistant_skill`，只作回答依据，不带动作、不给权限，清空业务数据时保留。

单据类目录（`contract`、`quote`、`statement`、`delivery`、`ticket`）只读取并返回 `link`，不写业务记录；`process` 带 `post` 表示标为已处理。报销票据只对放文件的本人和管理员可见，合同只对本人、总经理和管理员可见。服务器文件夹由 `INBOX_DROP_ROOT` 指定，以目录的 `drop_user` 名义走同一个 `upload`，不处理链接和正在写入的文件。来信只保存回复本系统的和发件人是往来单位的，只读打开邮箱，本身不触发业务动作；登记交期和放附件由自动办理规则办，默认停用。

## 总经理审批（2026-12-25）

- 规则：`procurement-rules/` 增加 `boss_purchase_amount`、`boss_purchase_days`（默认 7）、`boss_payment_amount`、`boss_sale_amount`、`boss_sale_margin`、`boss_overdue_ship`、`stock_review_amount`、`verify_new_accounts`，未送的字段保持原值；`boss_payment_since` 由系统在启用付款审批时记录，客户端不能提交。金额为空即不启用。
- 数据：`lean_boss_approval` 一行一次审批（kind：supplier/refund/project/claim/company/other/sale/shipment；status：pending/approved/rejected/void），`lean_boss_approval_line` 记到款项和累计可付上限 `limit`。付款事实仍只在 Payment、报销单和银行核销里。
- 采购不建审批行：沿用 `first_approved_by` 与审计。`purchase.approve`、`approve_first`、`amend`、`revision_confirm` 的审计带 `boss_approved` 和 `amount`，据此算出总经理批过的金额，付款时抵用。
- 付款：手工登记（`entries/{id}/pay|refund`、月结登记、报销核付、当场支付的费用）前检查，未批返回 409；银行和票据核销不拦，日期不早于 `boss_payment_since` 的提交补批。
- 接口：`boss-approvals/` GET（总经理、管理员、财务，`?status=`）；POST 空体为补提（财务），`{kind: 'other', title, payee, amount, reason?}`（财务），`{kind: 'shipment', project, reason}`（项目经理）；`boss-approvals/{id}/approve|reject|resubmit/` POST `{reason?}`。`approval-progress/` GET 对所有岗位开放，只返回本人有关的单据。`projects/{id}/readiness/` 增加 `release`：''、needed、pending、approved。
- 重要改动（`services/change_approval.py`）：规则增加 `boss_people`、`boss_due_date`、`boss_price_agreement`、`boss_budget`、`boss_reversal`、`boss_admin`（布尔，默认 false），`procurement-rules/` POST 开放给管理员和总经理。`core.actions.perform` 授权后先试办，要批的撤回写入并存 `kind=change` 的审批（`operation`、`payload`），返回 409 和 `pending_approval: true`；批准时以申请人账号重放原服务，照常授权和校验。`record.delete`、`module.purge`、`system.restore`、`inbox.revert` 只存内容指纹，批准后 24 小时内由申请人重新提交一次。请求中的密码不入库。

### 岗位风险研判和自动办理统计

- 管理员在 AI 设置中显式启用 agent_priority，旧配置默认关闭。工作日巡检后按本人可见的事项分组生成建议。仅向主模型发送分组序号、固定类别、数量、紧急及受阻计数和固定风险标记，返回值只决定当前列表排序。同额未核销支出与待核对进项票优先保留。权限、事项或模型可用性变化时按最新范围展示。不开启仍保留本地规则。
- 手动执行 agents/check/ 和打开工作台时，仅为当前账号安排其名下的办理。其他负责人由后台按岗位继续巡查，旧运行记录按已执行保留。排期记录按当前项目范围核验，交接后原负责人不再凭旧提醒查看或办理。
- 工作台 agents/suggestions/ 的 focus 和企业微信“今日重点”共用授权范围。documents 是组内明细去重计数，单条未分组事项计一条。模型无权写入单据。历史无目标指纹的核销建议要重新巡检后再确认。
- auto-rules/ 的 activity.progress 分开统计近 30 天岗位扫描、收件识别、助手处理及规则完成记录，未结按当前状态统计。不同记录可能指向同一业务，不能相加当作入账笔数。
