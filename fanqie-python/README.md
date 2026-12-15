# Fanqie Python client

这是从主项目抽出的独立 Python 项目，调用番茄公开书籍接口，提供搜索、书籍信息、目录、单章正文和 TXT/EPUB 下载。它不依赖桌面 EXE、CDP、Flask 或 Rust 编译环境。

## 项目里确认的接口

以下是仓库现有 Python 实现使用的上游路径；域名、参数和签名可能随服务端调整：

| 功能 | 请求路径 | 说明 |
|---|---|---|
| 搜索 | `/reading/bookapi/search/page/v/` | 返回书名、作者、简介等；服务端当前可能最多返回 10 条 |
| 目录 | `/reading/bookapi/directory/all_items/v1/` | 返回章节 `item_id` 和标题，目录标记的付费章节会跳过 |
| 单章正文 | `/reading/reader/full/v` | 获取加密正文，客户端解密并转为纯文本 |
| 批量正文 | `/reading/reader/batch_full/v` | 上游实现支持的批量正文路径 |
| 内容密钥协商 | `/reading/crypt/registerkey` | 按设备协商正文解密密钥 |

搜索/正文请求由随附的 `vendor/fanqie_all.py` 生成签名头并处理设备身份、密钥、解密与缓存。`detail()` 目前只从公开书籍页尽力取得书名；EXE 的 Tauri 详情命令没有被冒充成独立 Python HTTP 接口。

## 安装与使用

Python 3.10+，运行时仅使用标准库：

```powershell
cd fanqie-python
python cli.py search "书名关键词"
python cli.py detail 7373660003258862617
python cli.py chapters 7373660003258862617
python cli.py chapter 7373660003258862617 章节ID
python cli.py download 7373660003258862617 --format txt
python cli.py mp-download 7373660003258862617 --format txt
python cli.py sample 7373660003258862617 --limit 100
```

首次请求会注册匿名设备。设备状态、密钥、章节缓存和输出都存放在 `data/`，也可以用 `--work-dir` 指定其他目录。

### 多进程下载（推荐整本使用）

`mp-download` 用多进程绕开 Python GIL 的吞吐上限，默认 12 进程 × 3 线程、
每个线程的 Pace 间隔 0.2s，前 100 章中位耗时约 3.5 秒（约 30 章/秒）。
设备池持久化在 `data/mp_workers/p{i}/devices.json` 并跨任务复用，章节缓存会合并回
`data/store/<book_id>.jsonl`，缺失章节再次运行即可补全。

```python
result = client.download_parallel("7373660003258862617", fmt="txt")
```

完整压测数据、参数说明与注意事项见 [docs/multiprocess-download.md](docs/multiprocess-download.md)。
不要盲目加大进程数：超过约 36 个并发单元会触发限流，60 并发会严重变慢。

`sample` 是有界联调入口：最多 100 个未锁章节、单设备串行请求、动态节奏控制；遇到限流不会注册替代设备，已完成章节缓存后可续跑。正式整本下载仍使用下载器的 3 路并行与退避策略。

作为库调用：

```python
from fanqie_python import FanqieClient

client = FanqieClient()
books = client.search("书名关键词")
chapters = client.chapters(books[0]["book_id"])
result = client.download(books[0]["book_id"], fmt="epub")
print(result["path"])
```

本项目只处理可公开访问的免费内容，不提供付费章节解锁。请遵守服务条款与适用法律；上游接口可能限流、变更或不可用。

## 逆向来源与限制

`docs/exe参数设置.md` 记录了 EXE 的 CDP/Tauri 调用方式。结合 `backend/server.py` 可确认，页面通过 `window.__TAURI__.core.invoke('dispatch', {action, payload})` 调用 EXE 内的 `search`、`book_detail`、`create_download`、`list_jobs` 命令；这属于桌面应用内部命令，不是可独立调用的 HTTP API。2026-12-11 的记录指出 EXE 正文接口因上游签名变化返回错误，主项目已把正文下载迁到 Python。

仓库另有 `fanqie-dl-src/` 对 Android 客户端签名的研究，但其自身 README 标记部分签名仍未完成。本目录因此复用主项目正在使用的 Python 实现，而不是依赖 EXE 私有 IPC 或把未验证的 Rust 签名实现当作稳定接口。

`vendor/fanqie_all.py` 和其许可文本按 Apache License 2.0 随附；请保留 `LICENSE.fanqie_all`。
