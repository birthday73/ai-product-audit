# AI 商品审核官

基于视觉模型与规则引擎核验商品包装、附签和关联证明。模型读取图上事实，程序按规则版本生成结论，并保留可回查的材料与区域证据。源码位于 Q2/prototype，包含审核、标注、评估插件和本地工作台。

## 运行自建样例

在仓库根目录打开终端。使用 Python 3.10 或更新版本。

```powershell
cd Q2/prototype
python -B -m unittest test_b001_engine test_model_configuration
python -B app.py build --rules rules.jsonl --config config.json --out build_local
```

单元测试和规则构建可以离线运行。处理图片时，请选用支持 OpenAI 兼容 Chat Completions 接口且能接收图片的视觉模型。在同一个 PowerShell 窗口填入供应商提供的 API 基础地址、模型 ID 和 API Key。

```powershell
$env:OPENAI_BASE_URL = Read-Host "API 基础地址"
$env:OPENAI_MODEL = Read-Host "视觉模型 ID"
$env:OPENAI_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host "API Key" -AsSecureString)).Password
python -B app.py check-model --config config.json
```

基础地址可形如 `https://api.example.com/v1`，程序会自动追加 `/chat/completions`。`check-model` 发送一条文本请求来检查连接。图片能力可用下方自建样例验证。仅使用环境变量时，可以在当前终端更换供应商和模型，并复用已构建规则。

如需让产物固定使用某个供应商，可将 `config.json` 复制为 `config.local.json`，写入 `base_url` 和 `model` 后通过 `--config config.local.json` 重新构建。产物中的显式配置优先，API Key 始终从环境变量读取。

安装 Pillow 后可启用遮挡框校正和附签断点复核。

```powershell
python -m pip install Pillow
python -B app.py infer --input samples/holdout-check/inputs/tasks.jsonl --artifacts build_local --out predictions.jsonl
python -B app.py annotate --input samples/holdout-check/inputs/annotation_tasks.jsonl --targets samples/holdout-check/inputs/targets.jsonl --artifacts build_local --out annotations.jsonl
```

自建图片覆盖型号与规格配对、包装或附签取证、数值区间和整行遮挡。

## 竞赛工作台

工作台的归档浏览和比赛复跑依赖本地竞赛提交包中的资料目录、冻结产物与评测归档。解压完整提交包后，在该包的 Q2/prototype 运行 python -B workbench.py，打开 http://127.0.0.1:8765。这个源码仓库随附上面的自建示例，竞赛提交包在本地单独保存。
