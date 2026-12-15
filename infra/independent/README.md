# CH 独立数据库与项目文件服务

本目录对应隔离验证实例，使用 PostgreSQL 16、pgvector、PostgREST 及项目文件服务。三个容器都禁用网络，仅通过专用 Unix 套接字互通。没有生产域名、登录入口、真实模型授权或付费任务。外部调度插件保持禁用，迁移用的 cron、net 和 vault 命名空间为空。禁止把生产流量直接指向这套演练实例。

## 从干净环境演练

1. 使用本项目明确指定的 CH 服务器。创建仅 root 可进入的 `/opt/stardust-pg-stage`。代码与依赖置于该目录，目录内保持 `app`、`modules` 和 `run` 可被容器读取。单独建立私有的 `secrets`、`objects`。数据库目录 `pgdata` 归 999 所有、权限 0700，`run/pg` 归 999 所有、权限 0755，`run/rest` 归 33:65534 所有、权限 0750，`run/storage` 归 65534 所有、权限 0700。镜像摘要见启动脚本，文件服务基于现有工作进程镜像，附加依赖见 requirements.txt。
2. 启动 `start-db.sh`。通过受保护的输入流向新建的 `stardust_stage` 恢复已认证的业务迁移备份，使用 `pg_restore --single-transaction --exit-on-error --no-owner --no-acl`。此处需要含 recovery.checks 和 recovery.file_map 的专用备份。不得使用在线业务库作为目标。将本次审核的 59 份迁移 SQL 放在同级 migrations 目录，或在仓库原目录运行 prepare.py。
3. `prepare.py` 建立独立业务表，保留对照用的 src_ 模式，按外键顺序导入并校准自增编号，验证摘要及访问隔离，安装文件和临时链接策略。仅允许在新恢复的隔离环境执行一次。若脚本中断，请保留故障实例排查，并用干净环境重做，避免重复写入。
4. `import_files.py` 只接受按对象派生的导入密钥流，需要对应的 SDB2 文件。旧 SDB1 文件须在备份保管机先重新加密。每份文件先校验来源与内容摘要，再按 6 MiB 分块，用 CH 新生成的独立密钥重新加密。分块认证数据包括文件标识、编号偏移、名字、长度和媒体类型。文件密钥应与数据库备份分开保管。原备份主密钥不进入 CH。
5. 分别执行 `start-reader.sh` 和 `start-files.sh`。仅独立的读取角色访问只读业务接口。文件写入还须位于临时写入名单内，每次请求都核对归属和账号状态。导入账号不在名单内。材料上传链接限定单个对象和操作，上传成功即失效。下载链接与文件版本绑定。单文件上限为 50,000,000 字节，超过此值的任务归档需要在正式切换前单独适配。
6. 执行下方验收命令。上线前还需配置独立签发方、网关、限流和容量控制、分片和临时链接清理、任务调度、独立告警、异机备份与恢复。演练签名密钥仅供合成请求，不可复用于生产。账号兼容模块只覆盖旧格式校验和成功后生成新的校验记录。生产登录还需要身份数据迁移、并发更新保护、会话续期和撤销、找回与邮件验证。

## 复查

以下命令在 CH 的隔离目录执行。verify.py 创建两名临时用户和项目，用完清理，历史账号只做读取检查。rehearse.py 将数据库流式恢复到另一临时实例，校验所有迁移字段摘要、访问策略数量、文件索引和加密块摘要，最后关闭临时实例。上述恢复实例位于同一台 CH，异机恢复另行验收。

```bash
cd /opt/stardust-pg-stage
python3 -B verify.py
python3 -B rehearse.py
docker exec -i -u postgres stardust-pg-stage psql -XqAt -v ON_ERROR_STOP=1 -d stardust_stage < billing-audit.sql
```

在安装好依赖的本地环境运行 `python3 offline_checks.py` 可以测试密码校验兼容性、账号限制、加密块防篡改、下载范围和令牌限制。仅使用随机合成样本。真实密码校验记录、会话、密钥和个人数据不得写入源码、测试输出或发布日志。

如需暂停验证，先确认临时验收已完成，再依次停止 stardust-file-stage、stardust-pg-reader、stardust-pg-stage。保留私有数据目录和密钥。停用这些验证实例不会切换线上数据库。
