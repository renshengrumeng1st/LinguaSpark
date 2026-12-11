# 微信小程序复习同步

桌面端通过系统托盘里的「手机复习同步」生成配对码并执行首次导入。小程序用微信登录、确认配对和查看到期词卡。同步成功后，电脑可以关机。手机需要联网才能提交评分。一个微信账户绑定一个桌面词库。暂停同步后，可为同一份桌面词库重新配对。

## 启动同步服务

在仓库根目录执行。服务单独安装依赖。生产数据库使用 PostgreSQL。

```powershell
python -m pip install -r sync_service/requirements.txt
$env:LINGUASPARK_DATABASE_URL = 'postgresql+psycopg://db_user:db_password@db_host/linguaspark'
$env:LINGUASPARK_WECHAT_APP_ID = '<小程序 AppID>'
$env:LINGUASPARK_WECHAT_APP_SECRET = '<小程序 AppSecret>'
python -m alembic -c sync_service/alembic.ini upgrade head
python -m uvicorn sync_service.app:create_production_app --factory --host 127.0.0.1 --port 8000
```

容器从仓库根目录构建。`docker build -f sync_service/Dockerfile -t linguaspark-review .`。部署时先在同一镜像里运行 Alembic 迁移，再启动 API。环境变量通过部署环境的密钥配置提供。通过 HTTPS 域名反代服务并配置数据库备份、约 1 MiB 的请求大小上限和登录、配对接口限流。`GET /health` 可用于检查数据库和迁移状态。

## 配置微信小程序

1. 在微信公众平台配置小程序的合法 `request` 域名。把同一个 HTTPS 地址填入 `miniprogram/config.ts`。AppSecret 只配置在服务端。
2. 用微信开发者工具导入 `miniprogram/`，选择实际 AppID。项目中的 `touristappid` 是占位值。启用项目配置里的 TypeScript 编译插件后，打开模拟器或真机预览。
3. 电脑托盘打开「手机复习同步」，填入相同域名并生成配对码。小程序点「电脑同步」，输入配对码并确认。回到电脑点「完成绑定」，等到出现「复习进度已同步」。
4. 在小程序查看待复习卡片并评分。打开电脑上的「立即同步」可看到新进度。待复习页面下拉可重新检查 10 分钟后到期的卡片。

## 数据与冲突

- 首次绑定导入全部在学卡片及现有排期。桌面之后每 30 秒同步一次，断网操作保存在本机待传队列。旧复习日志保留在电脑。
- 卡片同步只携带词面、释义、明确由无上下文查词生成的 AI 例句和解释，以及复习进度。旧词条仍可同步词面和释义。PDF 原句、译文、文件路径、划词上下文、查词历史和模型凭证保留在本机。
- 服务端以操作编号去重。同一轮卡片在两端都被评过时，先被服务端接收的有效评分决定下次复习时间。桌面更新本地排期并清理未被接受的临时评分记录。
- 小程序「暂停电脑同步」会撤销该桌面凭证，已同步卡片仍可继续复习。请备份桌面学习数据库与云数据库，首版的重新配对面向同一份桌面词库。

## 用网页先验证

网页验证版和微信小程序使用相同的配对、到期查询、评分和同步接口。网页入口用单独生成的访问密钥登录。部署时为预览建立独立数据库，启动 `sync_service.browser:create_deployed_browser_app` 工厂，并在服务端设置 `LINGUASPARK_BROWSER_ACCESS_KEY`（至少 32 字符）。数据库环境变量与 Alembic 迁移命令沿用上文。反向代理可挂载在 `/linguaspark/`，转发时移除这一段路径。

桌面验证请用独立数据目录，因为同一份桌面词库只绑定一个同步服务与账户。从开发分支的工作树运行以下命令，将 Python 路径换成该项目现有的虚拟环境。这个变量只需为验证进程设置。

```powershell
$env:LINGUASPARK_DATA_DIR = Join-Path $env:LOCALAPPDATA 'LinguaSpark-WebPreview'
& 'C:/path/to/project/.venv/Scripts/python.exe' main.py
Remove-Item Env:LINGUASPARK_DATA_DIR
```

先在验证版电脑端加入几个词，再打开系统托盘「手机复习同步」，输入网页上显示的同步地址。生成配对码后，在网页的「电脑配对」中输入并确认。回到电脑点击「完成绑定」，同步后刷新网页即可开始评分。

## 开发验证

```powershell
python -m pytest -q tests_v2/test_review_sync.py sync_service/tests
npm --prefix miniprogram install
npm --prefix miniprogram run typecheck
```

HTTP 测试默认使用临时 SQLite。要验证 PostgreSQL，请在**专用于测试的数据库**运行同一套迁移，再将 `LINGUASPARK_TEST_DATABASE_URL` 指向该数据库。测试使用模拟微信身份交换。真机验证需使用项目 AppID、AppSecret 与已配置的 HTTPS 域名。不要对生产数据库执行测试。
