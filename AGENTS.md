# 项目协作说明

## 范围与约定
- 项目根目录为本文件所在目录；个人桌面 AI 记事本「拾页 · AI Notes」，已有 Git 仓库，保留现有历史；不自动提交或推送。
- 优先支持 Windows，交付不依赖目标机 Python/Node 环境的便携版和向导安装版；安装默认位置为 `D:\software` 下的软件目录，并创建快捷方式。
- 正式源代码、必要测试及构建脚本纳入版本管理准备；构建工具、虚拟环境、缓存、发布包统一在 `local-only/`。代理临时实验在根目录 `.agent-artifacts/`，两者均须忽略。
- README 只面向客户说明当前版本的安装、使用、安全与必要限制，不放历史版本变迁、调试或验收过程；主要版本变化和升级兼容说明统一在 CHANGELOG.md。开发与维护知识集中在本文件，避免过程日志。

## 数据与权限边界
- 离线笔记录入、浏览和关键词搜索不依赖 AI 或 GitHub。
- GitHub 授权不得写入日志、笔记数据库、云端或版本管理内容。用户于 2026-12-02 明确选择跨设备仅靠 GitHub 授权恢复 AI 配置：允许将 AI API Key 与地址/模型存放在原私有仓库的独立配置文件（可读取且会进入 Git 历史），设置页和用户文档须显著提示。密钥本机仍用 DPAPI，不写源码或日志。
- AI 只能使用本应用提供的笔记数据；不得执行模型返回的 SQL、代码、系统命令或任意文件操作。对话整理写入先预览确认；保存时自动分类可设免确认，仅改分类和标签。用户留空标题表示允许AI自动命名，不受分类开关影响，手填标题不得自动改写；所有异步写执行版本校验，失败保留已存数据；历史仅显式保存版本增加。
- 彻底删除仅明确用户操作：仅回收站、前置确认、整批一次备份，删除正文/历史及不再被剩余正文或历史引用的图片；不清除既有备份或GitHub历史，不宣称安全擦除。AI apply/organize不允许触发删除。
- 整库同步须有冲突检测、写入前备份与并发保护，不静默覆盖分叉数据。
- 构建测试只使用隔离的测试数据，不触碰真实用户笔记，不实际发布到 GitHub，也不调用收费大模型接口。

## 技术栈与入口
- Python 3.12+ / PySide6 6.8.3 / 标准库 sqlite3、urllib。`main.py` 初始化数据根目录、QLockFile 单实例后先由 `accounts.py`/`ui_login.py` 选择账号及验证，成功才构造该 profile 的 Settings、Store、MainWindow；用 PyInstaller onedir 打包 Windows x64，不依赖 WebView。
- `shiye/ui_main.py` 主界面及同步调度；`ui_settings.py` API/GitHub 设置；`ui_assistant.py` 限定范围的对话；`ui_common.py` 工作线程回调与确认预览。GUI 操作只能在 Qt 主线程做，网络在 Jobs 工作线程做。
- `store.py` CRUD/置顶/手动历史/PNG图片/快照/备份/AI事务，schema user_version=3（兼容读入v1/v2，1.11增加folders与note_locations）；`sync.py` GitHub协议与笔记、AI配置独立状态机；`ai.py` classify/enrich自动标题及结果白名单；`config.py` 设置/DPAPI/配置迁移；`network.py` HTTPS及无重定向传输。
- history.seq仅全库内部流水号；save_version(note_id,expected)是唯一新增快照入口，保存当前完整note，不改note mtime。普通save/AI/pin/trash/restore不留版本。manual policy以application_id=0x53484D31标记，旧marker0先保护备份后每note保max(seq)，当前正文/保留snapshot JSON不改；已marker启动不再剪。Store(...,migrate_history=False)用于rawremote/base，仍schema升级但不压历史；sync基线必须rawremote digest+bytes，不能用normalize后的local配rawbase。incoming旧库replace也先保护再整理。
- Store.list(summary=True)用于主列表/助手选择列表，SQL只返回正文前400字符；搜索WHERE仍匹配完整body，AI发起后get完整所选内容，禁止把摘要当AI全文。分类distinct查询避免另读全库。相同归一化标题/正文/分类/标签保存或AI建议不写历史/mtime，不制造同步dirty，仍先执行乐观锁。
- Store.bulk(ids, action, expected)支持trash/restore/pin/unpin/purge；BEGIN IMMEDIATE后校验全部ID/视图/expected，单事务；no-op不写历史。purge备份失败全不删，共享与其他历史图片须保护。默认标题去常见Markdown标记及空白规范化前24字符。
- 主列表ExtendedSelection，Ctrl/Shift及Ctrl+A原生支持；全选仅当前筛选结果，刷新按ID保留选择。setCurrentItem必须传NoUpdate，不可破坏多选；guard前捕获ID，不能在重建后解引用旧QListWidgetItem。Delete快捷键只绑定列表并触发确认，不能全局截走正文删除键。批量操作expected绑定用户看到的updated_at，编辑草稿先guard再刷新当前项版本。
- `note_list.py` NoteList使用ScrollPerPixel、110ms OutCubic角度滚轮过渡，触控板pixelDelta直接应用，拖动/按键停动画；uniform大小有界。主列表按当前结果连续编号，非持久ID/历史号；本机list_sort desc/asc（置顶优先，语义结果仍相关度优先）、list_view_mode summary/titles，约82/36px行高、单行title，源码标题规范化空白，hover完整标题/时间/摘要。reload重建前捕获topID/offset及多选，恢复滚动锚点；不得解引用clear后的item。仅notesList特定style紧凑，不全局改变助手/历史列表。
- 自1.10列表上方仅分类/时间筛选、全选QCheckBox/计数/时间↑↓小按钮/摘要开关两行；搜索放editor_panel顶部不占列表竖向空间。无批量按钮和多选提示行，Ctrl/Shift/Ctrl+A及列表Delete保留。右键NoteList仅接管按下/释放不切currentItem，QMenu.popup非阻塞；已选行保多选，未选行只select不load草稿；动作绑定打开时ID/expected版本，后台reload不能把确认升级到新版本。右键置顶/取消直接生效不确认，删除/恢复/purge仍走确认、乐观锁和必要备份。全选仅筛选结果、原生选择变化更新checkbox且不发clicked。
- 长文性能：输入changed只能document.characterCount/blockCount，不能每键toPlainText复制全文。隐藏preview不setMarkdown；默认>30k字/>600blocks/密集表格/超长行走分页（12k字/150行/180cells每页），只排当前页，完整源码不截断。setPlainText始终source+pages初始，短Markdown粘贴仍可preview。set_preview_mode('single')是用户显式整篇排版，大文默认No确认+busy，编辑后手动refresh避免每键巨排，NoHTML/图片白名单不变。set_split_mode复用原source/preview，分页按UTF16页范围、整篇按滚动比例近似联动，75ms source滚动debounce。全屏主窗口隐藏导航/列表/元数据后最大化保边框，同body保undo/草稿/预览页；全屏/分栏操作使用NoteEditor上方独立紧凑工具行，不放空TabWidget corner（split移除全部tabs会隐藏corner）。
- MainWindow.save_note默认auto_ai=False/new_blank=False，Ctrl+S及guard只保存当前，不AI/不切空白/不新增history。submit_note仅提交按钮调用auto_ai=True/new_blank=True；Ctrl+S留空标题意愿在当前编辑会话_auto_title_pending保留到提交，手改标题取消。save_manual_version先保存再save_version；长文>20k异步commit并保稿只读，失败不清；保存成功不load全文，提交只清一次。guard遇saving_note/maintenance_busy不能导航/退出。
- folders(id,name)和note_locations(note_id,folder_id,archived)单层互斥；默认Store.list排除位置row，trash跨所有位置，助手/sync空库判定all_locations=True并检查空folder。move_notes整批expected并更新mtime，无history；trash/restore保位置，purge删location。metadata非空才扩digest保持旧空元数据基线；reconcile union空folder、重名canonical化并remap位置，同note分叉副本继承remote位置，原ID保local。rename_folder expected_name+normname唯一；delete_folder expected_name+完整成员mtime快照绑定，release移回inbox或trash活动note，已有trash不复活，不purge历史/图；trash前保护备份失败整批回滚。ui_folders独立管理窗口创建/重命名/内容/删除，带备份的删除走Jobs且模态pending禁关闭；reconcile三方folder删除vs未变不复活，remote改名vslocal未变采remote，冲突copy引用的已删folder必要保留。
- 侧栏仅folder_button进入ui_folders，无folderPicker；search_scope仍列实际folder。文件夹面板QListWidget.IconMode用本机SP_DirIcon图标网格，单击只选、双击open_folder只在面板浏览；accept/“确定”才设置opened_folder，Close不切主界面，且确认前再查folder存在。新建/改名/删除/打开全部在QMenu.popup右键，空白仅新建，浏览页提供返回；内部NoteList与首页共享note_list_item编号/摘要/置顶/日期/36或82px行高，查询summary不拉全文。选中条件须item.isSelected，Qt获取焦点时可能仅currentItem自动设首行，不能误启用确定。
- ui_note_tree.GroupedNotesTree助手scope使用summary+批量locations，按inbox/archive/folder可折叠及组checkbox，标题/摘要切换不改变checked IDs或对话范围；只有leafID进入模型。搜索search_scope支持inbox/archive/folder:id/global，仅query非空时覆盖当前视图；关键词/语义/合并都通过search_location_options，同一category/time，global不含trash，切侧栏跟随scope，清query回当前视图。
- backup_policy仅managed-backups.json新登记的白名单auto理由可轮换，旧未登记/手动/迁移保护/cloudrestore备份绝不自动删除。新auto最多5份/256MiB目标，最新至少1份；内容去重/streamblobhash不全库bytes，SQLitebackup流式；失败不允许purge/replace，prune只成功新登记后最佳努力且拒link/junction/hardlink。
- maintenance普通清已识别可重建cache不删notes/token/settings/baseline/pending/backups；云重建双确认、先private下载验证/HEAD再强制保护备份，多文件原子发布+回滚，保其他profile及设置/AIKey/PIN/configreceipt，无网络写API。Jobs维护期间maintenance_busy禁快捷保存/新sync；恢复成功销毁旧session并一次skip_history_migration重开保完整rawremote；MaintenanceRecoveryRequired前缀时停止编辑/同步供恢复，不重启timer。
- math_markdown只从源码识别\\(...\\)/\\[...\\]/$/$$，跳codefence/inline/indent；先opaque随机占位经NoHTML Markdown importer，再QTextCursor替本机shiye-math SHA图片，非白名单资源不放行。math_render纯Qt有界LaTeX子集/矩阵/分式/根号/脚本，无外部工具/网络/宏执行，不支持保源码；expr4096/nodes1000/depth24/image4096x2048，小LRU缓存像素预算8M、当前页16M及160公式上限；显示公式页边界保整体，保存原文不变。
- pdf_export用Qt QPdfWriter整篇native文档A4多页，含草稿图片/公式，输出与当前preview页/分页mode无关；black/green白底主题只影响独立文档。GUI线程排版不得后台读Qt，长文明确busy，临时PDF同目录生成再replace失败保原；不引入QtPrintSupport/浏览器依赖。
- `theme.py` normalize_theme/style_for/palette_for支持light/dark，默认light且非法值回light，STYLE/dark_palette仅旧兼容别名。main.py按本机Settings.theme给app，MainWindow也显式设；Settings外观保存立即apply_theme。NoteEditor默认light，set_theme不setPlainText、不丢sourcecursor/selection/undo/revision/草稿图片/分页；hidden只改样式+失效cache，visible仅当前boundedpage重排保scroll。Qt repolish可恢复旧隐式palette，editor受保护PaletteChange/StyleChange需维持当前theme。theme是本机偏好不扩云协议。
- 布局自1.8按用户要求恢复1.5经典外观：200px深青sidebar，light默认亮工作区；左栏新建/全部/回收/AI/同步/存储/设置，header_panel仅heading/列表折叠/备份/恢复，无topbar。列表约355px，正文伸缩，Ctrl+\\折叠保草稿选择并还原宽。classic样式只覆盖widgets，不能回滚后台同步、长文、容量或主题API。storage每30秒stat及reload刷新，详情后台聚合；底部同步进度保留，sidebar状态wordwrap。
- `storage_usage.py` SQL聚合非BLOB明文，file扫描锁外；逻辑text/image/history与物理库不能重复相加，backup/cache/aux分桶，symlink/junction跳过，hardlink去重（Windows DirEntry.stat ino0需Path.stat），磁盘free另列，不显示伪GitHub余量。Store.export_database用sqlite backup API写同目录临时文件+原子rename，backup也复用，不通过全库bytes以支持超cap本机备份；UI导出worker。 
- `editor.py` NoteEditor组合Markdown源码/预览，正文11.5pt、160%行高、24px阅读边距，标题/段落/列表/引用/代码块/表格用QTextBlockFormat及原生frame实际排版，不依赖Qt不支持的CSS。相同内容跳过重排，重排保阅读位置，跨笔记setPlainText重置preview cursor及滚动（仅setValue(0)会被隐藏tab显示时尾部cursor拉到底）。图片草稿内存、SHA白名单资源和NoHTML必须保留。
- 用户已选择 OpenAI 兼容协议，不擅自改用 Claude SDK。模型不预设：用户从 `/models` 拉取或手填；调用 `/chat/completions`，返回 JSON。语义搜索用完整笔记分批重排，不使用 embeddings；输入超限明确报错，不截断。
- GitHub 使用 PAT，默认复用当前账号私有 `ai-notes`，同账号优先复用已有repo设置；已知repo无权限/404不得另起版本号仓库。不是OAuth浏览器流程；AI写入只能create/update，合并新建保留原文、禁删，更新绑定原updated_at。

## 数据与同步不变量
- 便携版由 EXE 同目录 `portable.flag` 标记，数据在 `data/`；安装版在 `%LOCALAPPDATA%/ShiyeNotes`；开发/测试可用 `SHIYE_DATA_DIR` 隔离，禁止指向真实笔记做测试。
- notes.db 含文字/置顶/图片/历史，`settings.json` 仅非秘密偏好及配置同步版本，`secrets.bin` Windows DPAPI（绑定 Windows 用户），`sync-state.json` 本机笔记基线。云端单独 `ai-config.json` 使用版本化白名单含AI Key，不含GitHub Token；不上传本机基线/备份/完整settings。非 Windows 密钥仅内存保存，跨平台打包未验证。
- v1启动先备份再事务升级（notes.pinned、images表），远端v1在临时库迁移再替换；全未置顶且无图时digest兼容v1基线，不能因结构升级误判数据分叉。使用1.1后其他设备也应升级，旧版不能读新库。
- 图片以SHA256作ID、PNG BLOB入库，images与笔记同事务，未保存草稿图片不得提前落库；单图8MiB、2400万像素，IHDR及hash后端校验，GUI解码前尺寸预检，历史图片不自动回收。
- Store 用 RLock 与每次操作的短连接；`sqlite3.Connection` 上下文不会关闭连接，必须显式 close（Windows 替换数据库前尤其重要）。快照用 backup API，替换前完整校验 schema 顺序/类型/约束、笔记和历史数据，再备份并原子替换。
- 分块请求最多4个daemon worker并发，tree/commit/ref协调线程串行；取消不join阻塞socket。metadata→upload复用本run parent snapshot，无重复GET；manifest为权威，仅legacy迁移时删notes.db，旧客户端后来再写notes.db不自动采用。GitHub.upload_config发密钥前必须清repo-cache并再verifyprivate，不能为省请求跳过该敏感边界。
- `chunked.py` 远端256KiB内容寻址块、notes-manifest.json；本地仍SQLite，GitHub.configure_storage(root,snapshot_provider)仅实际Sync启用分块，默认legacy低层接口保留协议测试兼容。metadata固定HEAD，legacy读取notes.db，新上传一个GitData tree/commit+non-force ref原子发布所有块与manifest，删除current tree不再引用的父版块及旧notes.db，历史保留。不force、不跨HEAD拼块，块/full sha256及Git blob SHA1均验证。
- 容量自1.6：本地save无旧45MiB库总量门槛；MAX_DATABASE_BYTES=512MiB仅同步/导入安全cap，MAX_MANIFEST_BYTES=1MiB可容2048chunks；CHUNK_SIZE256KiB及format1不变。旧legacy单文件仍45MiB读取保护，与GitHub100MiB单文件API阈值分开；新上传走分块。512不是GitHub配额、不宣称无限或整512真实运行验收。所有设备需1.6才能收>45MiB。
- 单篇MAX_NOTE_BYTES=32MiB=title/body/category/tags UTF8+distinct正文图片实际BLOB长度，SQL length不拉图到Python；正文50万字、单图8MiB保持。Store.save/apply/validate current+history同规则，失败图片/历史整事务回滚，历史累计不受单篇合计约束。大于512仍可本机记/流式备份，但受限导入不能恢复大于512，须明确告知。
- 同步比较逻辑digest与manifest SHA；1.3后远端格式需新版，不让旧1.2混写。覆盖前备份、分叉确认、三方合并与取消边界均保留。
- `reconcile.py` 三方合并纯快照：Sync.run(background=True)上传开始前捕获snapshot，网络期间CRUD照常入库，下轮上传新改动。sync-base.db/json存共同版本，下载remote/base/local在独立目录merge，短锁CAS/重试3次后替换。不同note自动合并；同id分叉保local原id并remote活动冲突副本，保历史/图片。protected_ids防未存草稿被remote覆盖，UI textChanged更新frozenset，worker不得读Qt。下载后基线设remote digest而非merged，merged新改动仍pending。
- Sync.has_pending_changes为UI快门，仅stat和小配置hash；clean-local.json持久已确认文件指纹，重启相同数据也不snapshot/digest；cache失效保守后台检查。启动/手动查远端，空闲不轮询。remote-checkpoint.json存已校验rawmanifest/GitSHA/head/tree，仅current ref匹配复用；每run重新verifyprivate，正常no-op2GET(repo/ref)，同head config已确认且摘要未变则跳过配置请求。
- 同步期间UI不锁读写，done无notes_changed不reload，dirty不load_current；允许AI/分类和bulk并行，所有写仍expected保护。Jobs.submit_sync daemon，关闭先guard(auto_ai=False)保存草稿再cancel/abandoncallbacks，AI前台仍等待。网络仅示低干扰后台标识不弹启动成功窗。同步中禁止换账号、整库恢复和并行云配置写；可保存本机设置下轮处理。
- 上传前pending-sync.json存repo/digest/oldsha，无token/key；回执取消/失败下次按远端完整内容逻辑hash确认才能恢复共同基线，mismatch保留冲突。所有网络前后及local write/replace/baseline/import前cancel检查，Store原子操作不可中途强杀。下载校验再备份替换，网络绝不持store/settings锁。
- 重新选择助手笔记范围清空对话；Enter发送/Shift+Enter换行，IMEpreedit/commit不误发，完整纯文本QTextCursorEnd追加，网络worker拿deepcopy历史不读Qt。ui_diff左右全文NoWrap：original_view只读原文红色range，editor修改稿可编辑绿色range，按(note,field)独立QTextDocument保undo/cursor；两侧纵横滚动比例双向同步并防反馈，Alt+Up/Down分别定位原稿/修改稿对应hunk。文档列表按文件夹分组，单处撤销/整篇恢复/排除新建，手改触及hunk禁单处undo防覆盖输入。current_original_text只是raw当前片段Python串，不维护第三个隐藏Qt全文。diff预算24000chars/400lines/乘积40000外线性prefixsuffix定位整体，全文不截断；180ms debounce而非每键copy/diff。preview_changes仅Accepted且再次expected/validate后修改传入list，取消不动，空list助手跳过Store.apply。AI分类/标题仅正文前6000字符（明确excerpt），search/organize仍完整所选。提交才自动enrich；手动分类建议及整理确认保持，旧结果不覆盖新草稿。
- 配置v2：ai-config.json六AI字段+preferences={sync_minutes,sync_ai_config}，允许AI全空同步偏好；v1完整AI仍严格读且digest保持原值，configs_equivalent仅用于迁移，不代替CAS。偏好变化dirty/revision；proxy/PAT不dirty。PAT、repo/login、设备代理、路径、基线不上传，不因“所有设置”泄露授权。旧配置等价时升级v2，新设备默认空配置优先恢复remote。
- 保存设置本机写后立即accept，以main.settings_sync_pending排队后台；首次填写Token也可后台授权，不在模态设置页等待。Settings.export/import/mark_ai_config_changed和Sync.sync_config/prepare/resolve_config接口保留，仍只处理配置；跨账号key必须显式重新绑定。进度通过Jobs.sync_progress回主线程，完成块bytes/total可计算比例，版本检查/commit未知总量busy，不提前宣称全任务完成。
- `network.py` Transport(proxy_url)仅HTTP/HTTPS代理，''系统/环境、direct直连，拒绝凭据/SOCKS/PAC；保TLS校验/无跨host重定向，用thread-local opener。github_proxy仅本机不随AI配置导出，GitHub真实请求20s/fake签名不加timeout。设置网络页匿名test_connection仅官方/meta/rate_limit，无Token笔记；错误分类timeout/refused/TLS/DNS/HTTP并脱敏，403有响应不是超时且不等于Token失效。
- 浏览器入口只打开官方GitHub登录/Token创建页，不等于OAuth回调。用户没有提供OAuth Client ID；不能直接用账号密码调用GitHub API，不收集密码、不借用其他应用ID。以后补OAuth须用本产品注册标识。

## 账号与登录（1.9–1.10）
- 用户于2026-12-03最终明确：新账号默认无密码，自动显示名用户N（本机索引最大N+1）；未设密码选账号即进入。只有设置页主动填写用户名+6位ASCII数字PIN才启用，前导零保留；已有PIN改名/改密码验证原PIN。用户名/PIN与GitHub账号对应，私有仓库 `account-lock.json` 明文可读，pin空字符串表示未启用；PAT永不入该文件/历史/日志。本功能只是界面门槛，不加密数据库、备份或云端，不防本地文件访问或旧客户端。
- `account-index.json` 仅公开login/username/path/active；新库位于数据根accounts/<规范login>，每库独立Settings/DPAPI/Sync/base/cache；原账号legacy path='.'原位保留。严格拒绝损坏索引/锁、跨目录/账号、链接及junction，不将损坏当未设密码。root QLockFile覆盖所有profile。
- startup仅账号元数据/锁和Settings，未通过前不得实例化Store/MainWindow、读标题列表/正文/历史或启动笔记同步。新Token先验证私有repo+读取remote锁，远端PIN通过后才登记protected profile，避免取消/崩溃留下默认空PIN索引；register_verified_remote先落锁后公开index。无密码账号不弹强制设置流程。
- 新用户Token建/复用ai-notes；已有账号离线使用本机锁；换机Token先恢复remote用户名/锁并验证，有效remote SHA/digest以remember_verified_remote记基线，避免进入后立刻改PIN被当首次分叉。legacy首次检查remote无锁才补默认无PIN doc；未绑定的旧离线库由已验证Token账号明确选择原位绑定，否则留旧库建独立profile。
- sync_account_lock是独立小文件CAS状态机，空PIN doc也同步用户名，无doc零请求；account-lock-state.json仅repo/SHA/digest/pending摘要，local与remote双改/删除/不确定回执不匹配拒绝覆写。读取/发布均私有校验，发布前重新verifyprivate，固定blobSHA/大小/白名单校验。无笔记变化同HEAD且lock摘要已确认可跳过锁GET，不破坏轻量no-op；has_pending_changes仅读小锁hash，PIN/用户名变更即使AI同步关闭也待同步。
- 自1.10无需Token可选仅本地：最多一个kind=local、login='local:default'（仅metadata非Gitlogin）、path='local-account'身份，register_local仅建metadata/lock不读Store；本地锁v2含kind/account_id，Git锁v1/AI协议不变。旧索引继续可读，缺失/损坏local或非legacy锁failclosed；Git传输validator拒绝local锁，sync_account_lock本地disabled零请求。本地可独立改名或设PIN且仅本机留存，设置不排远端任务；main标题用account_label，未绑定显示启用同步。
- 本地后续可配置Token启用同步：Settings.bind_local_account先guard(auto_ai=False)/jobs空闲、本地PIN、Token、remotePIN并确认AIKey/PIN可读历史及双副本；bind_local_verified后台SQLite backup复制notes.db及settings/secrets至新Gitprofile，原local含备份/缓存完全不动，目标不继承sync/cache/旧基线；已有同Gitprofile或目标拒覆盖。remote锁验证后优先，否则沿local用户名/PIN成Git锁，AI显式rebind，index最后发布active新Git。复制停timer/usage/startupsync并禁旧窗，完成销毁旧session再验证新Git，不能原地把当前local Store指向remote。原local仍可选但后续两份独立，不自动互合。旧未绑定根库不因local选择被接管，提供打开原目录及备份恢复说明。
- settings profile模式不允许原地换Token指向另一repo，改走账号选择；切换前guard(auto_ai=False)并等待所有jobs（含同步），关闭销毁旧窗口后再验证新账号，不能让旧回调写新库。Qt启动/切号选择期间quitOnLastWindowClosed=False，主窗口期间True。

## 运行、测试与构建
```bat
python -m venv local-only\venv
local-only\venv\Scripts\python.exe -m pip install --cache-dir local-only\pip-cache -r requirements.txt
local-only\venv\Scripts\python.exe -B main.py
local-only\venv\Scripts\python.exe -B scripts\run_tests.py quick
local-only\venv\Scripts\python.exe -B scripts\run_tests.py ui
local-only\venv\Scripts\python.exe -B scripts\run_tests.py full
local-only\venv\Scripts\python.exe -B scripts\run_tests.py changed shiye\store.py --list
build-portable.cmd
build-installer.cmd
```
- 两个根 CMD 可独立构建，各自 `--check` 只做静态检查，不构建。构建前需要上述开发依赖（最终用户不需要）。不自动下载工具。
- Inno Setup 6 ISCC 定位顺序支持 ISCC_PATH、PATH、注册表、`local-only/tools/InnoSetup6/ISCC.exe` 与常见路径；没有则清晰报错。不得在无授权情况下下载执行安装器或改全局配置。此开发机编译器是用户授权后从官网所链官方 GitHub release 安装到项目 local-only，不能假设其他电脑已有。
- `scripts/build_windows.py` 构建编排，`generate_icon.py` 从原创设计生成 ICO；`packaging/shiye.spec` 显式排除无关 Qt；`shiye.iss` 中文/英文安装向导，`ChineseSimplified.isl` 保留上游署名。版本号目前在 `shiye/__init__.py`、构建脚本、spec 和 iss 均为 1.13.0，升级时保持一致，保持安装器AppId不变。
- 包输出 `local-only/release/ShiyeNotes-1.13.0-windows-x64-portable.zip`、`ShiyeNotes-1.13.0-windows-x64-setup.exe`。构建目录在 local-only/build，各模式隔离；清理前审查目标，绝不能删除真实 portable data。
- 测试分层由scripts/test_manifest.py显式列文件依赖；未知test文件报错，changed未映射保守full。run_tests.py默认quick完整后端+4取消退出（无QtWidgets），ui独立Qt，full全部含模拟RTT；--list仅AST不执行，不能说通过。临时数据强制.agent-artifacts/test-runs，日志/逐项耗时local-only/test-results；skip算incomplete非通过。安全关键测试不为减数删除，迭代定向、发布full。
- 2026-12-03按用户精确批准清理2,960,249,251 bytes可重建产物：旧release仅portableZIP，1.8两类包及解压整树保留；旧解压剩余data/授权/备份及陌生文件原样迁local-only/preserved-account-data/<原目录>，逐文件hash核验。不是删除用户笔记；venv和Inno本地工具保留。后续清理仍重新审查，不复跑扩大旧清理脚本目标。
- Windows Qt测试真实显示窗口，隔离.agent-artifacts；当前640项，含schema3文件夹/归档、手动历史与备份策略、维护恢复、助手对话/diff、单页分栏和既有容量/网络/主题/长文回归。test_toolbar_theme保留文件名但断言现sidebar/header_panel，不再要求顶部导航，防复制旧布局约定。Windows目录handle暂态占用tests.fs_helpers有限重试失败仍抛，不忽略功能失败。
- Git Bash 调cmd需 `MSYS2_ARG_CONV_EXCL='*' cmd.exe /d /c 'D:\yang.xie\workspace\notebook\build-portable.cmd'`（使用当前项目真实绝对路径，installer同理）；否则MSYS可能转换 /c 导致只打开提示符，或cmd未继承预期cwd。exit0不代表构建，必须检查实际发布文件及构建输出。
- 2026-12-03 v1.8经典布局对照隔离启动1.5.0发布包和截图核对，backend/schema/config未回退；373项完整回归复跑通过，定向23项通过，两类根脚本构建成功。最终ZIP解压EXE验证列表折叠恢复/存储窗口、授权长文保存回读、网络阻塞继续保存且约0.74s退出、批量回收恢复/purge及备份通过。源码窗口亮深切换通过；发布EXE外观页UIA模态驱动超时，不能记为发布主题切换通过。真实GitHub/收费AI/跨实体设备及安装卸载未验收。
- 1.9验证：最终账号/列表源码完整429项64.82s通过且0skip；两类根脚本构建成功，最终ZIP未含DB/settings/密钥/账号配置。Windows UIA实际解压EXE以隔离合成账号验证错误PIN无主窗、正确PIN后保存回读、设置页切换销毁旧窗再验证及正常退出；屏幕CopyFromScreen无效handle，未宣称发布截图通过，源码Qt.grab摘要/单行模式已看图。新增首次登录帮助链接仅做定向UI复跑；真实GitHub/收费AI/实体换机及安装卸载仍未验收。源码venv Python启动器可能另起子进程，UIA应使用实际窗口PID；frozen直接EXE无此问题。设置模态在UIA为主窗Window子级，不能只RootChildren找；单控件枚举在PowerShell会展开成单AutomationElement，数组索引处理。
- 1.10验证：紧凑列表/右键/全选/Delete定向30项通过，账号52+UI20通过；完整454项59.87s通过且0skip。Qt.grab已看摘要/最小1080×680单行截图，列表top约86、viewport高474。两类独立脚本构建成功；实际EXE首次无Token选择local→保存回读→设置用户名/PIN→重启错PIN拦截/正确进入及exit0。绑定在隔离fake验证原local保留、Git目标含完整notes/history/images、拒已有目标、remotePIN及确认取消不复制；真实GitHub联调/实际Token绑定、实体换机及安装卸载仍未验收。最终账号选择增加默认active，账号72项复跑；关闭阶段原生异常后改main在app仍存活时deleteLater+sendPostedEvents清MainWindow，退出定向27项及两次独立EXE/最终ZIP本地完整流程正常exit0；不能从该现象推断所有Windows环境无原生退出问题。
- 1.11验证：完整582项104.34s通过且0skip，最终编辑工具行改动另定向20项通过；schema3位置/手动版本/备份去重与新登记轮换/云恢复回滚/助手IME与diff均隔离fake，未访问真实AppData笔记或网络。两独立打包成功，CHANGELOG随包；最终ZIP EXE实际UIA保存版本后正文保留、提交新空白、全屏及分栏切换、退出0。Ctrl+S发布EXE SendKeys被桌面拒绝，仅Qtshortcut测试通过不宣称EXE键盘验收；真实收费AI/GitHub/覆盖安装卸载/物理跨机未验收。源码Qt.grab主界面、专注分栏/单页及差异窗口已看图；split空Tab时角落控件会隐藏，工具行独立于tabs。
- 1.12验证：完整633项159.69s通过0skip；助手可折叠范围/全文审阅逐处undo与手改/文件夹窗口/rename-delete同步及pin免确认/四搜索scope/数学和PDF隔离回归。用户授权123.md原字节未变，58公式全部render、0错误；导出PDF6页且末尾结果汇总存在，黑色PDF首张实际渲染已看，绿色配色单测和公式亮深截图通过。最终EXE实际UIA文件夹创建重命名、打开助手group tree及保存版本/提交/专注split、exit0，无真实AI/云。两类包构建成功；原生IME/真实Git/收费AI/安装卸载/跨实体机仍未验收，PDF含公式完整导出在源码Qt验证，UIA导出文件对话框未端到端驱动。
- 1.12.1验证：仅folderPicker占位/配色修正，32项相关UI定向通过，实际light/dark sidebar及popup grab已看；无全量重跑。两类根脚本构建成功，EXE隔离UIA创建/重命名文件夹、打开助手、正常exit0，ZIP EXE与验收文件一致且无用户数据。应用数据/schema/同步协议未改。
- 1.13验证：完整639项224.11s通过0skip；最终移除冗余隐藏原段Qt控件后72项定向通过、另1项网格右键两种删除方式通过（当前测试总数640，未将新增1项说成已跑full）。源码Qt.grab图标网格/文件夹内首页式笔记/AI双全文截图已看；两独立脚本构建成功，EXE隔离UIA选择图标→双击内部笔记→确定切主视图→exit0通过。仅UI/共享row构造变化，schema/云协议无变；未真实AI/云/覆盖安装卸载验收。
- UI 回归注意：guard() 可能保存并重建 QListWidget，旧 QListWidgetItem 将被销毁，必须在 guard 前保存 ID，不能 guard 后解引用旧 item。
- Qt/PySide6 使用 LGPL v3 动态库分发，源码入口、许可证和替换权说明见 THIRD-PARTY-NOTICES.md；许可证随包保留。程序未商业签名。
