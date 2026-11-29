# 居家 KTV：歌词同步、网页点歌和深夜 Bar

手机用网易云放伴奏，电脑把歌词投到大屏上，朋友打开网页就能点歌。整套代码是和 Codex 一边聊一边改出来的。

- 手机：安卓手机，网易云音乐「随心唱」放伴奏，蓝牙连 K 歌音箱
- 电脑：通过无线调试（ADB）读手机当前的歌名和进度，网页显示歌词
- 大屏：电视或投影，HDMI 接电脑，浏览器全屏

不投屏，不采集音频，网页本身不出声。

## 现在有的功能

- 歌词跟着手机走：暂停、切歌、拖进度，网页一起变；歌词快了慢了可以按 ← → 微调
- 网页点歌：搜索、加入歌单、立即播放、切下一首、暂停和继续；歌单可以上移、下移、置顶
- 自动接唱：一首唱完自动放歌单里的下一首
- 随机一首：从播放历史里抽一首熟悉的歌
- 歌词背景：先找这首歌的 MV 静音播放；没有就按歌词里的意象（海边、雨夜、星空……）找 B 站或 YouTube 的空镜；在场的人都能换背景，所有屏幕一起换
- 署名和祝福：可以写代点、合唱的人，歌开始时公屏出一条祝福
- 送花、祝福弹幕，火箭和嘉年华（需要管理员确认）
- 下一位准备提醒、公开的播放历史、无操作自动进入纯歌词模式
- 深夜 Bar：酒单、手机下单、吧台管理页、幸运转盘

## 需要什么

- 一台安卓手机，装了网易云音乐，开了「无线调试」
- 一台和手机在同一个 Wi-Fi 下的电脑（macOS、Windows、Linux 都行），装了 Python 3.9 以上和 [ADB](https://developer.android.com/tools/adb)
- 带麦克风的蓝牙音箱，电视或投影

## 在自己电脑上跑起来

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
adb pair <手机IP>:<配对端口>      # 手机「无线调试 → 使用配对码配对设备」
adb connect <手机IP>:<端口>
.venv/bin/python -m ktv_sync --adb "$(which adb)" --open-browser
```

macOS 也可以直接双击 `start-local.command`。

浏览器会打开 <http://127.0.0.1:8765>。在手机上放一首歌，歌词就出来了。按 `F` 全屏。

连不上的时候先看手机状态：

```sh
.venv/bin/python -m ktv_sync --adb "$(which adb)" --diagnose --duration 10
```

本地模式不需要登录，适合自己一个人或一家人用。

## 放到服务器上，让朋友用手机点歌

分两头：服务器跑网页，手机旁边的电脑跑“采集端”，把手机状态传上去、把点歌命令带回来。

**服务器**（放在 Nginx 等反向代理后面，要有 HTTPS）：

```sh
python -m ktv_sync --cloud --public-view \
  --public-origin https://ktv.example.com --base-path /ktv \
  --publish-token-file /etc/ktv/publisher.token \
  --require-google-login --google-client-id-file /etc/ktv/google-client-id
```

- `publisher.token`：自己生成一串随机字符，采集端用它证明身份。例如 `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`
- `google-client-id`：在 Google Cloud 控制台建一个 Web 应用的 OAuth Client ID（不是 Client Secret），用来让朋友登录后点歌。只看歌词不用登录

**手机旁边的电脑**：新建 `data/cloud-bridge.json`

```json
{ "url": "https://ktv.example.com/ktv", "tokenFilePath": "cloud-publisher.token", "dataDir": "." }
```

把同一个 token 存成 `data/cloud-publisher.token`，然后运行 `sh ./start-cloud.sh`。

**可选的环境变量**（都在服务器上设）：

| 变量 | 作用 |
|---|---|
| `KTV_BAR_ADMIN_EMAIL` | 吧台管理员的 Google 邮箱。不设就没有人能进吧台管理页 |
| `KTV_GIFT_ADMIN_EMAIL` | 审批火箭和嘉年华的管理员邮箱 |
| `KTV_YOUTUBE_API_KEY_FILE` 或 `KTV_YOUTUBE_API_KEY` | YouTube Data API v3 的密钥，用来搜背景视频。不设也能用，只是没有 YouTube 候选 |

`data/` 目录里是运行数据和密钥，已经写进 `.gitignore`，不要提交。

## 测试

```sh
.venv/bin/python -m unittest discover -s tests     # 574 项
node --test tests/*.cjs                             # 前端检查，需要 Node.js
```

## 已知的限制

- 只支持安卓手机加网易云音乐。iPhone 没有 ADB，读不到播放状态
- 手机锁屏、网易云弹窗、歌曲没有播放权限时，网页点歌可能切不过去
- 背景视频是浏览器直接加载网易云、B 站、YouTube 的官方播放器，本项目不下载、不转存任何音视频。能不能播取决于这些平台
- 歌词和 MV 用的是网易云网页端的公开接口，接口变了就会失效
- 酒单里的鸡尾酒图片是 AI 生成的

## 目录

- `ktv_sync/`：服务端和采集端（Python，aiohttp）
  - `adb.py` 读手机状态，`lyrics.py` `matching.py` 找歌词，`song_control.py` `phone_control.py` 点歌和切歌
  - `mv.py` `backgrounds.py` `scenery.py` 找背景视频，`bar_orders.py` 吧台，`bridge.py` `relay.py` 云端采集
  - `static/` 网页
- `tests/`：测试
- `samples/`：一份示例歌词

## 一起改

欢迎提 issue 和 PR。改之前先跑一遍测试；新功能请带上测试。

## 许可

MIT，见 [LICENSE](LICENSE)。
