# 音乐室官方素材工作流

## 目标与边界

当前目标是把游戏内可识别的全部音乐录音纳入本地音乐室，并为有人声的角色曲补齐可追溯歌词、中文翻译和时间轴。技能音效、普通音效和角色语音先登记数量，不进入当前交付范围。

音乐室不依赖 QQ 音乐或其他第三方音乐平台：不读取账号、会员下载、客户端缓存、私有接口或平台歌词文件。音频与基础歌词只采用游戏官方 APK、官方 Addressables 和官方 MasterBook；中文翻译及时间轴由本项目本地维护。这样即使第三方服务、会员状态或文件格式变化，曲库仍能重建。

音频和歌词均属于本机私用内容，只能保存在被 Git 忽略的 tracker 报告/提取目录与 Helper `MusicLibrary`。不得提交到 Helper 源码、GitHub Release、公开 CDN 或 `mmtm-assets-fallback`。

## 统一身份模型

清单把“作品”和“录音”分开：

- `workKey`：逻辑作品。例如 `character-song/CHR_000149`、`bgm/BGM_001`。
- `recordingKey`：可播放录音。例如 `character-song/CHR_000149/full/ja-JP`。
- `variant`：`full`、`short`、`monologue`；不能把试听短版计作完整版。
- `language`：录音实际演唱语言。翻译语言是歌词属性，不能冒充新的音频版本。
- `catalog primaryKey`：官方资源身份；Bundle 文件名只是该版本下的传输对象，不能作为跨版本曲目 ID。

每个录音都要记录官方 catalog、完整包提取、补充热更新提取、Helper 曲库和 Master 声明的存在状态。只有目录里有一个同名 WAV，不足以证明来源或完整性。

## 来源优先级

1. 官方当前 `appVersion`、`assetVersion`、`masterVersion` 是版本权威。
2. 当前官方 Addressables catalog 提供热更新音乐的主键和 Bundle 映射。
3. APK/XAPK 的 `complete` 提取提供包内 BGM、Jingle 和本地角色曲；必须满足全部 Unity 对象原始字节覆盖率 100%。
4. `official-music-bundles` 补充提取只对清单中精确列出的热更新 Bundle 声明完整；每个选中 Bundle 内的所有 Unity 对象仍要保留原始字节。
5. `CharacterProfileMB` 提供角色曲标题、演唱者和歌词键；`CharacterMB` 提供角色名与实装时间；`MusicMB` 提供游戏 BGM 播放表。实际文本从官方语言 `TextResource*MB` 获取。
6. Helper `MusicLibrary` 是私有消费层，不是上游权威。旧存档音频必须与 tracker 提取结果通过稳定键和内容哈希重新对账。

## 阶段与验收

### M0：来源清单

```powershell
python music_inventory.py `
  --extraction-root D:\NewProjects\mmtm-apk-tracker\extracted\4.20.0 `
  --library-root D:\NewProjects\memento\mementomori-helper-master\MusicLibrary `
  --sync-official `
  --output reports\music-inventory-latest.json
```

验收：基础提取必须为 `complete` 且 raw coverage 为 1；每个 catalog 资源只按真实 primary key 计一次；输出明确列出缺失、遗留曲库、版本不一致和 M1 Bundle 计划。

开发期间可用 `--skip-content-hashes` 快速查看结构，但最终 QA 必须计算内容 SHA-256。

### M1：官方热更新音乐提取

```powershell
python music_extract.py `
  --inventory reports\music-inventory-latest.json `
  --workers 4
```

工具只接受清单记录的当前官方版本，支持已有文件复用、临时文件续传和中断后 manifest 续跑。完成条件同时包括：

- 所有计划 Bundle 已下载并记录大小、SHA-256；
- 每个 Bundle 都可由 UnityPy 读取；
- 选中 Bundle 内所有 Unity 对象都有原始字节；
- 546 个预期官方音乐 primary key 均出现并成功导出音频；
- 无缺失主键、Bundle 读取失败或原始对象缺口。

提取完成后把结果作为补充提取重新对账：

```powershell
python music_inventory.py `
  --extraction-root extracted\4.20.0 `
  --supplemental-extraction-root reports\music-extracted\<assetVersion> `
  --library-root D:\NewProjects\memento\mementomori-helper-master\MusicLibrary `
  --official-catalog reports\music-sources\<assetVersion>\catalog.json `
  --master-dir reports\music-sources\master_<masterVersion> `
  --official-app-version <appVersion> `
  --official-asset-version <assetVersion> `
  --official-master-version <masterVersion> `
  --output reports\music-inventory-latest.json
```

### M2：私有曲库摄取

摄取必须从已核验的 tracker 结果生成 staging 目录，再原子切换 Helper 的 `.library-source.json`。文件名和目录布局可以为播放器优化，但来源身份、内容哈希、时长、语言和 variant 必须保留。切换前后都要运行 inventory；不得先清空现有曲库再尝试下载。

验收：官方/包内所有 included 录音都在 `MusicLibrary`，内容哈希与提取文件一致；没有把短版、独白、音效或语音错误归入完整版角色曲；旧存档中无法证明来源的文件保留为待审，不覆盖官方版本。

### M3：音乐室展示

播放器按作品聚合、按录音版本切换。默认展示完整角色曲和 BGM；短版与独白作为版本标签，不与完整曲目重复占主列表。页面在本地曲库暂时不可用时仍应显示清单和明确状态，不能把一次扫描失败解释为“资源总数为 0”。

验收至少覆盖：曲目总数和筛选数一致、选择录音后标题不被 sticky 顶栏遮挡、播放/暂停/上一首/下一首/循环/音量可用、切换筛选不丢当前播放上下文、缺失文件有可诊断原因。

### M4：歌词、翻译与时间轴

歌词数据分三层保存：

1. `official transcription`：官方 MasterBook 原文，保留 StringKey、Master 版本和语言。
2. `project translation`：项目维护的中文翻译，记录来源录音、译者/生成方式、审核状态和修订版本；不得伪装成官方译文。
3. `timeline`：绑定录音内容 SHA-256 的时间轴。基础格式为毫秒级逐行区间，逐词时间可作为后续增强。

时间轴制作顺序为：自动语音对齐生成草稿、人工校准段落和副歌、播放器实听 QA。任何音频内容哈希变化都使旧时间轴进入 `needs-review`，不能按文件名静默复用。纯 BGM 不强制歌词；独白可使用逐句文本，但要与角色曲歌词分开。

最终验收：所有有人声 included 录音都有官方原文或明确的 `official-text-missing` 状态；中文翻译和时间轴分别统计草稿、已审、需复核；播放器可在原文、中文和双语间切换，时间轴不会因短版/完整版混用而漂移。

可从最终 inventory 生成逐录音生产队列：

```powershell
python music_lyrics.py `
  --inventory reports\music-inventory-latest.json `
  --output reports\music-lyrics-worklist.json
```

队列会区分官方原文、官方简中本地化、需要项目翻译、短版待截取对齐、独白文本尚未映射和时间轴待制作，并把时间轴绑定到音频 SHA-256。

## 每次版本更新

先重新同步官方版本并生成 inventory。若 `assetVersion` 变化，只下载新计划中尚未由相同 SHA-256 覆盖的 Bundle；若 `masterVersion` 变化，只刷新受影响的标题、歌词和角色元数据。旧报告与音频保留到新 staging 完整验收后再切换，避免音乐室再次出现全空状态。
