# 售后客服

首次使用复制 `config/config.example.json` 为 `config/config.json`，填入 IMAP、模型和授权信息；也可在 `home.local.txt` 写入已有售后数据根目录的绝对路径，复用其中的 config、data、state。不要提交本机路径、授权信息和邮件。模型写作规则在 prompts 下，可用 model.skill_path 指向自定义文件。

启动工作台，进入 http://127.0.0.1:8765/#aftercare → 设置，开启每日定时并保存。工作台服务每 30 秒检查北京时间，浏览器可以关闭。错过时间后当日启动会补跑；已完成当日不重复，次日重新计时。中断的任务重启后可继续；失败重试一次，仍失败查看最近结果及采集日志并手动处理。

采集按邮箱过滤配置归案并写入 data/reports；仅为 US 待写或更新案件调用模型和翻译服务。开启前确认允许将有关内容交给所配置的模型及翻译服务（Google、MyMemory）。定时任务不发送、不批准、不标记回复。请在回复草稿中复核后复制至 Seller Central。
