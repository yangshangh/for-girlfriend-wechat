# 微信每日提醒修复版

保留原来的模板字段和 config.txt 格式，修复外部接口异常导致整次推送中断的问题。原压缩包中的 config.txt 已原样保留，供本地使用。

## 放回 GitHub 运行

1. 解压项目，将 `.github/workflows/weixin.yml`、`main.py`、`cityinfo.py`、`requirements.txt`、`tests/`、`.gitignore`、`config.example.txt` 和本说明放入原仓库根目录。`.github` 是隐藏目录，也需要更新。
2. 在仓库 **Settings → Secrets and variables → Actions → New repository secret** 新建 `WECHAT_CONFIG`。值为原来 `config.txt` 的全部内容，支持原来的 Python 字典格式或 JSON。请将私有配置留在本地；`.gitignore` 已忽略 `config.txt`，此前已提交的文件不会因忽略规则而自动移除。
3. 打开仓库 **Actions → weixin → Run workflow** 手动运行一次。若显示工作流已禁用，先重新启用。
4. 默认每天北京时间 **08:00** 自动运行，沿用旧文件的实际 cron 时间。原注释写的“中午 12 点”与旧 cron 不符。若需要中午 12 点，把 cron 改为 `'0 4 * * *'`。

程序优先读取 `WECHAT_CONFIG`，环境变量为空时仍兼容程序旁的 `config.txt`。公众号的 AppID、AppSecret、模板 ID 和接收人 OpenID 必须仍然有效；接收人应关注对应公众号/测试号。沿用旧模板时无需重建字段。

公开仓库连续 60 天没有活动时，GitHub 可能自动禁用定时工作流；这需要在 Actions 页面重新启用。调度也可能延迟，08:00 不是准点送达承诺。[GitHub 官方说明](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)

## 本地预览与运行

需要 Python 3.12。进入解压后的项目目录执行：

```console
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python main.py --dry-run
```

`--dry-run` 完全离线，不获取微信凭证，不访问天气接口，不发送微信；显示的是备用天气和文案，接收人和模板 ID 已隐藏。它用于检查配置与模板内容。

确认需要实际发送时执行：

```console
python main.py
```

还可以使用 `python main.py --config 路径/config.txt --dry-run` 指定配置文件；环境变量 `WECHAT_CONFIG` 的优先级更高。

## 修复内容

- 两个 Actions 更新至官方当前的 v7，固定 Ubuntu 24.04、使用 Python 3.12 系列；requests 更新至 2.32.5。保留可在 Windows/Linux 安装的 zhdate 0.1 wheel。
- 所有接口使用 HTTPS，连接超时为 5 秒、读取超时为 15 秒。只读 GET 对网络异常和部分临时 HTTP 错误最多尝试 3 次。
- 天气接口返回 HTML、空响应、结构变更，或每日一句服务不可用时，记录警告，使用备用文案继续发送生日和恋爱提醒。天气服务本身长期不可用时，备用文案会持续生效，需要另换天气数据源。
- 删除两个 `eval()`，配置改为 JSON/安全字面量解析，天气改为 JSON 解析，兼容 `var cityDZ = {...};` 包装。
- 微信失败时记录真实错误码和说明，并提示常见处理方向。若是明确的凭证无效/过期响应，重新获取凭证后重试该条消息一次。
- 发送 POST 超时或返回不明确时不自动重发，以免微信已接收后重复推送。请检查微信后再决定是否手动重跑。
- 某位接收人发送失败时继续处理其他人，最后有任一失败就以非零状态退出，让 Actions 显示失败。
- 删除 Windows 专用的 `pause`；固定用北京时间计算日期；修正农历生日跨春节时取错农历年的问题；生日天数统一为整数。
- 公历 2 月 29 日按下一个实际闰日计算；农历三十日遇到该月只有二十九日时，寻找下一个存在该日期的年份；农历仍采用原有的普通月语义，不新增闰月生日格式。
- 保留 `date`、`city`、`weather`、`min_temperature`、`max_temperature`、`love_day`、`note_en`、`note_ch` 和所有 `birth*` 模板字段。增加配置检查、日志脱敏和离线回归测试。

本地测试使用模拟的微信响应，不会使用你的凭证或发送消息。真实微信送达、账号权限、模板状态和 GitHub 云端运行仍需在你的仓库手动运行一次确认。微信接口返回成功表示已受理，最终送达还受微信平台处理影响。

## 本次验证记录（2026-12-02）

- Windows / Python 3.12.5 的独立虚拟环境中安装 requirements.txt 成功。
- 29 项离线回归测试全部通过，覆盖接口异常、GET 有限重试、POST 不盲目重发、微信错误码、凭证刷新、部分接收人失败、配置解析、北京时间和农历生日。
- 只读访问实际天气接口及每日一句接口，两个接口均返回可由修复版解析的数据；接口后续可用性仍取决于服务方。
- 原 config.txt 在其他工作目录下的离线预览成功；配置文件和城市数据与原压缩包逐字节一致。
- Actions YAML 已解析检查。未使用真实凭证获取微信 token 或发送消息，未在 GitHub 云端触发工作流。

官方 Action 用法：[setup-python](https://github.com/actions/setup-python)、[checkout](https://github.com/actions/checkout)。
