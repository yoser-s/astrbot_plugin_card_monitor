# 卡片监控转发（astrbot_plugin_card_monitor）

监控 QQ 群里的卡片消息，按「监控组」提取数值并按阈值原样转发到私聊或群。

适用于 NapCat / OneBot v11（`aiocqhttp`）平台，例如「QQ 经典农场」的蜜薯价格卡片。

## 示例

![QQ 经典农场卡片示例](docs/example.png)

卡片文字：`薯来宝，数来宝！今日蜜薯价格422枚福气币！`

当规则配置为：

- 关键词：`蜜薯价格`
- 正则：`蜜薯价格\s*([\d,]+)\s*枚`
- 最低值：`400`

这条卡片会提取到数值 `422`，命中规则并转发到配置的目标。

## 功能

- **监控组**：一个监控组 = 一个或多个群号 + 多条规则 + 多个转发目标，可建多组
- **规则**：关键词粗筛、正则提取数值（第 1 个捕获组）、最低值 / 最高值（闭区间）
- **原样转发**：命中后转发原始 JSON 卡片；发送失败自动降级为文字摘要
- **私聊兜底**：私聊目标会先发文字摘要，再发卡片，避免部分 QQ 客户端不显示 JSON 卡片
- **去重**：可按「相同内容 / 同一发送者 + 相同内容 / 同群 / 同群 + 同一发送者」四种范围去重，支持按天去重
- **转发节流**：按组设置「启动等待 → 转发指定条数 → 休眠 → 循环」，避免短时间集中转发
- **夜间休眠**：默认 02:00–07:00 暂停转发并保持监听群静默，开始/结束向指定群发通知
- **组内静默**：开启「屏蔽本组群消息」后，该组内所有群不会触发回复、指令或 AI，只保留卡片监控与转发
- **WebUI 管理页**：可视化编辑监控组、规则、目标，并支持用真实文本测试规则
- **旧配置迁移**：自动把旧版扁平配置迁移为「默认监控组」

## 安装

把插件目录放到 AstrBot 的插件目录：

```bash
cd /AstrBot/data/plugins
git clone https://github.com/yoser-s/astrbot_plugin_card_monitor.git
```

重启 AstrBot。

## 使用

1. 打开 AstrBot WebUI
2. 进入「插件管理」→「卡片监控转发」
3. 打开页面「卡片监控」
4. 新建或编辑监控组：
   - 填群号（回车添加，可一次粘贴多个）
   - 添加匹配规则
   - 选择转发目标（好友私聊 / 群聊）
   - 需要静默群消息时，打开「屏蔽本组群消息」
   - 需要控制转发节奏时，填写「启动等待 / 每批条数 / 批间休眠」
   - 需要夜间停止发送时，在「夜间休眠」里设置时间段和通知群
5. 点「保存配置」，立即生效，无需重启

页面里的「测试规则」可以直接粘贴一条真实卡片文字，确认能否命中以及提取到的数值。

## 数据结构

配置保存在：

```text
data/plugin_data/astrbot_plugin_card_monitor/monitor.json
```

示例：

```json
{
  "version": 2,
  "enable": true,
  "blocked_groups": [],
  "dedupe_seconds": 600,
  "dedupe_scope": "sender",
  "dedupe_daily": false,
  "night": {
    "enable": true,
    "start": "02:00",
    "end": "07:00",
    "notify_groups": ["123456789"],
    "pause_private": false,
    "start_text": "夜间休眠开始：02:00-07:00 暂停自动转发，群消息保持静默。",
    "end_text": "夜间休眠结束：已恢复自动转发。"
  },
  "groups": [
    {
      "id": "default01",
      "name": "蜜薯价格监控",
      "enabled": true,
      "silent": false,
      "start_delay": 0,
      "batch_size": 0,
      "batch_sleep": 0,
      "group_ids": ["123456789"],
      "rules": [
        {
          "id": "rule0001",
          "name": "蜜薯价格",
          "keyword": "蜜薯价格",
          "pattern": "蜜薯价格\\s*([\\d,]+)\\s*枚",
          "min": 400,
          "max": null,
          "enabled": true
        }
      ],
      "targets": ["private:123456789"]
    }
  ]
}
```

### 字段说明

| 字段 | 说明 |
| --- | --- |
| `enable` | 插件总开关 |
| `blocked_groups` | 兼容旧版保留的全局静默群；新配置建议使用组内 `silent` |
| `dedupe_seconds` | 去重窗口（秒），0 表示不去重 |
| `dedupe_scope` | 去重范围：`content` / `sender` / `group` / `group_sender` |
| `dedupe_daily` | 是否按天去重；开启后当天相同范围只发一次，第二天重置 |
| `night.enable` | 是否启用夜间休眠 |
| `night.start/end` | 休眠时间段，`HH:MM` 格式，支持跨午夜 |
| `night.notify_groups` | 休眠开始/结束时接收通知的群号 |
| `night.pause_private` | 休眠时是否连私聊转发也暂停 |
| `night.start_text/end_text` | 开始/结束通知文案 |
| `groups[].silent` | 是否屏蔽本组所有群的消息（只保留卡片转发） |
| `groups[].start_delay` | 启动后等待多少秒再开始转发，0 表示立即开始 |
| `groups[].batch_size` | 每批最多转发多少条；0 表示不限 |
| `groups[].batch_sleep` | 每批转发完成后休眠多少秒，再开始下一批 |
| `groups[].group_ids` | 该组监控的群号 |
| `groups[].rules[].pattern` | 正则，第 1 个捕获组为数值；没有捕获组时取整个匹配 |
| `groups[].rules[].min/max` | 数值阈值，闭区间，`null` 表示不限 |
| `groups[].targets` | `private:QQ号` 或 `group:群号` |

## 规则示例

只匹配价格大于等于 400 的蜜薯卡片：

```json
{
  "name": "蜜薯价格",
  "keyword": "蜜薯价格",
  "pattern": "蜜薯价格\\s*([\\d,]+)\\s*枚",
  "min": 400,
  "max": null,
  "enabled": true
}
```

## 转发节流

每个监控组独立计时：

1. 插件加载或保存配置后，先等待 `start_delay` 秒
2. 开始转发，最多连续转发 `batch_size` 条
3. 达到条数后休眠 `batch_sleep` 秒
4. 休眠结束后重新开始下一批，循环往复

`batch_size` 填 `0` 表示不限条数；`batch_sleep` 填 `0` 表示不额外休眠。

## 去重范围

- `sender`（默认）：同一发送者 + 相同内容，忽略来源群。同一个人在多群重复发同一张卡只转一次，不同人发的相同文字仍会分别转发
- `content`：只看内容，最省消息；不同人发的相同文字也只转一次
- `group`：同一群 + 相同内容，旧行为
- `group_sender`：同一群 + 同一发送者 + 相同内容，最严格

如果卡片代表每个发送者各自的库存，推荐 `sender`；如果是全服统一行情，推荐 `content`。

开启「按天去重」后，当天相同范围内只转发一次，第二天自动重置，适合当天价格固定、第二天才变的场景。此时去重窗口不再生效。

## 夜间休眠

默认在 `02:00-07:00` 暂停自动转发：

- 休眠期间不再向群内转发卡片
- 所有正在监听的群仍然保持屏蔽指令状态，不会触发 AI 回复或其它插件
- 休眠开始和结束时，向 `notify_groups` 里的群各发一条通知
- 如需连私聊转发一起暂停，打开「休眠时也暂停私聊转发」
- 时间段支持跨午夜，例如 `22:00-07:00`

## 注意事项

- 仅支持 `aiocqhttp`（NapCat / OneBot v11）
- 私聊目标会先收到文字摘要，再收到卡片；群聊目标只发卡片
- 开启「屏蔽本组群消息」后，该群不会再触发 AstrBot 的 AI 回复或其它插件指令
- 更新插件后建议重启 AstrBot；只改页面 HTML 时刷新 WebUI 即可

## License

MIT
