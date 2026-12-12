# 微信小程序复习同步

桌面端通过系统托盘里的「手机复习同步」生成配对码并执行首次导入。小程序用微信登录、确认配对和查看到期词卡。同步成功后，电脑可以关机。手机需要联网才能提交评分。每个账户有一台正在同步的电脑。可以恢复到空白电脑，或为当前电脑更换同一服务的地址。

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

容器从仓库根目录构建。`docker build -f sync_service/Dockerfile -t linguaspark-review .`。部署时先在同一镜像里运行 Alembic 迁移，再启动 API。环境变量通过部署环境的密钥配置提供。通过 HTTPS 域名反代服务，配置数据库备份和约 1 MiB 的请求大小上限。服务会对登录和配对请求限流。部署在反向代理后时，只信任该代理的转发头，以便服务识别实际请求来源。`GET /health` 可用于检查数据库和迁移状态。

## 配置微信小程序

1. 在微信公众平台配置小程序的合法 `request` 域名。把同一个 HTTPS 地址填入 `miniprogram/config.ts`。AppSecret 只配置在服务端。
2. 用微信开发者工具导入 `miniprogram/`，选择实际 AppID。项目中的 `touristappid` 是占位值。启用项目配置里的 TypeScript 编译插件后，打开模拟器或真机预览。
3. 电脑托盘打开「手机复习同步」，填入相同域名并生成配对码。小程序点「电脑同步」，扫描二维码或手动输入配对码。手机确认后，电脑会自动显示六位核对码。对照两端数字，一致后在电脑点「数字一致，完成绑定」。
4. 在小程序查看待复习卡片并评分。打开电脑上的「立即同步」可看到新进度。待复习页面下拉可重新检查 10 分钟后到期的卡片。

## 数据与冲突

- 首次绑定导入全部在学卡片及现有排期。桌面之后每 30 秒同步一次，断网操作保存在本机待传队列。旧复习日志保留在电脑。
- 卡片同步只携带词面、释义、明确由无上下文查词生成的 AI 例句和解释，以及复习进度。旧词条仍可同步词面和释义。PDF 原句、译文、文件路径、划词上下文、查词历史和模型凭证保留在本机。
- 服务端以操作编号去重。同一轮卡片在两端都被评过时，先被服务端接收的有效评分决定下次复习时间。桌面更新本地排期并清理未被接受的临时评分记录。
- 小程序「暂停电脑同步」会撤销该桌面凭证，已同步卡片仍可继续复习。换机时也可以直接由手机确认替换，旧凭证在新电脑完成配对后失效。

## 更换地址和电脑

- **从临时 IP 换到正式域名**。将新旧地址指向同一套同步服务和同一个数据库，并在服务端用 `LINGUASPARK_SYNC_ORIGINS` 列出允许迁移的完整 HTTPS 地址，以逗号分隔，例如 `https://192.0.2.1/linguaspark,https://review.example.com/linguaspark`。升级并重启同步服务后，在当前已绑定的电脑上点「更换地址」。电脑通过挑战应答核验新地址，只在验证成功后切换，并承接现有词库、游标及待同步操作。地址列表应只包含由你控制的服务入口。
- **换机或重装**。在空白电脑上点「恢复云端词库」，用同一个手机账户扫码并确认替换，然后完成双端核对。新电脑按页下载已同步的词卡和排期，恢复可在重启后继续。旧电脑里的 PDF 原文、历史日志和尚未上传的改动需要用本地备份保留。
- 配对核对和恢复需要使用匹配版本的桌面、服务和手机应用。已有有效桌面凭证可继续用于日常同步。服务升级前执行 Alembic 迁移。

## 部署网页并发放账号

网页和微信小程序使用相同的配对、复习和同步接口。网页采用邀请制，每人领一枚独立的个人登录凭证。微信小程序按微信身份登录，两种身份分别管理。部署网页时启动 `sync_service.browser:create_deployed_browser_app` 工厂。数据库环境变量与 Alembic 迁移步骤沿用上文。反向代理可挂载在 `/linguaspark/`，转发时移除这一段路径。

从旧版共享网页账号升级时，先停止旧版网页服务并备份数据库，然后执行迁移。如需保留共享账号原有词库，在启动新版服务前执行一次 `adopt-preview`，明确将旧词库交给一位使用者。这个操作保留词卡、排期和桌面绑定。旧共享会话和升级前未完成的配对码在迁移后失效。如果必须回退到旧版服务，需要使用与旧版匹配的迁移前数据库备份。

```powershell
python -m alembic -c sync_service/alembic.ini upgrade head
python -m sync_service.account_admin adopt-preview preview-owner
python -m sync_service.account_admin create tester-alice
python -m sync_service.account_admin create tester-bob
python -m uvicorn sync_service.browser:create_deployed_browser_app --factory --host 127.0.0.1 --port 8000
```

首次部署可直接从 `create` 开始。将命令输出的登录凭证分别交给对应使用者。网页「退出」会撤销当前登录会话，「登录会话」可逐个撤销其他会话。该会话尚未完成的配对也会失效。管理员可用 `python -m sync_service.account_admin rotate tester-alice` 换发凭证，或用 `python -m sync_service.account_admin revoke tester-alice` 停用网页登录。两项操作都会撤销该账号现有的手机和网页会话，桌面绑定与词库继续保留。

桌面验证请用独立数据目录，因为同一份桌面词库只绑定一个同步服务与账户。从开发分支的工作树运行以下命令，将 Python 路径换成该项目现有的虚拟环境。这个变量只需为验证进程设置。

```powershell
$env:LINGUASPARK_DATA_DIR = Join-Path $env:LOCALAPPDATA 'LinguaSpark-WebPreview'
& 'C:/path/to/project/.venv/Scripts/python.exe' main.py
Remove-Item Env:LINGUASPARK_DATA_DIR
```

先在验证版电脑端加入几个词，再打开系统托盘「手机复习同步」，输入网页上显示的同步地址。生成配对码后，可用手机相机扫描电脑上的二维码直接打开网页，也可在网页的「电脑配对」中手输配对码。按页面提示完成双端核对，同步后刷新网页即可开始评分。

## 开发验证

```powershell
python -m pytest -q tests_v2/test_review_sync.py sync_service/tests
npm --prefix miniprogram install
npm --prefix miniprogram run typecheck
```

HTTP 测试默认使用临时 SQLite。要验证 PostgreSQL，请在**专用于测试的数据库**运行同一套迁移，再将 `LINGUASPARK_TEST_DATABASE_URL` 指向该数据库。测试使用模拟微信身份交换。真机验证需使用项目 AppID、AppSecret 与已配置的 HTTPS 域名。不要对生产数据库执行测试。
