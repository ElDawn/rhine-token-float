# rhine-token-float

WorkBuddy 的桌面悬浮看板，实时显示：

- 今日积分 / 按会话 TPS / 当前会话摘要 / 任务栏迷你条
- WorkBuddy 国际或国内账号的积分余额、月度套餐用量

## 运行

需要 Windows 和 Python 3（Tkinter 内置）。

```bat
pip install cryptography
python token_float.py
```

或者直接运行 `start_token_float.bat`（会优先找本机 Python 3.14 的 `pythonw.exe`，找不到就用系统 `pythonw`）。

## 数据来源

- WorkBuddy 本地数据库 `~/.workbuddy-ai/workbuddy.db`
- 本机的 WorkBuddy 登录凭据（仅在本机读取，只用于请求 WorkBuddy 官方接口）
- WorkBuddy 官方积分接口
- 同目录下的 `plan_quota.json`（官方积分读取失败时的备用显示）

没有内置任何密钥。
