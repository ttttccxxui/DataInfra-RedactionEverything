# E2E 合成测试语料说明（SYNTHETIC TEST DATA）

> **合规与数据来源声明**：本目录（`e2e/corpus/`）下的全部文本文件与 `expected.json` 真值标注均为**人工合成/虚构测试数据**，仅用于端到端脱敏功能与行业包召回率评测。
>
> 文中出现的姓名、身份证号、手机号、电子邮箱、通讯地址、银行卡号/账号、企业/医院/机关名称、病案号、公文号、客户号及交易流水号等内容**均非真实个人隐私或真实业务记录**；如有雷同，纯属巧合。

## 目录清单

| 行业包 | 路径 | 样本数 | 数据属性 | 评测脚本 |
|---|---|---|---|---|
| 金融 | `e2e/corpus/finance/` | 3 份（`doc_01.txt` ~ `doc_03.txt`） | 合成测试数据（`synthetic`） | `python e2e/industry_recall.py finance` |
| 政务 | `e2e/corpus/gov/` | 3 份（`doc_01.txt` ~ `doc_03.txt`） | 合成测试数据（`synthetic`） | `python e2e/industry_recall.py gov` |
| 法律 | `e2e/corpus/legal/` | 5 份（`contract_01.txt` ~ `contract_05.txt`） | 合成测试数据（`synthetic`） | `python e2e/industry_recall.py legal` |
| 医疗 | `e2e/corpus/medical/` | 4 份（`record_01.txt` ~ `record_04.txt`） | 合成测试数据（`synthetic`） | `python e2e/industry_recall.py medical` |

## 合成数据标识约定

为避免合规审计或代码审阅将评测语料误判为真实敏感信息，本目录统一遵循以下标识规范：

1. **语料正文首行标识**：每份 `.txt` 文件第 1 行必须包含统一声明头：
   ```text
   [合成测试数据 / SYNTHETIC TEST DATA] 本文件内所有姓名、证号、电话、地址、账号、机构与业务编号均为人工虚构，仅用于脱敏评测，不涉及任何真实个人或机构信息。
   ```
2. **真值文件元数据标识**：每个行业包的 `expected.json` 必须包含以下元数据字段（以 `_` 开头，`e2e/industry_recall.py` 自动跳过不计入样本遍历，并在记分卡中展示）：
   - `"_synthetic": true`
   - `"_data_source": "synthetic"`
   - `"_disclaimer": "本目录所有语料均为人工合成/虚构测试数据，仅用于脱敏评测，不包含任何真实个人隐私或机构信息。"`
3. **新增语料红线**：严禁向本目录提交任何真实客户、患者、员工或业务文档；新增样本必须由人工虚构或脚本合成，并补齐上述两类标识。
