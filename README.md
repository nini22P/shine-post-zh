# shine-post-zh

闪耀路标：成为你的偶像！汉化项目

## 如何打包

1. 新建 `raw` 文件夹，里面放入 `exefs` 和 `romfs`
2. 新建 `fonts` 文件夹并放入对应字体
3. 运行 `./pack.bat`（初次运行请根据提示操作）

* `pack.bat --rebuild-fonts`：强制重新烘焙字体
* `pack.bat --clean`：清空 `build\romfs` 与构建缓存后重新打包

## 工具详细使用说明

### 1. `tools/sp_tool.py`

依赖 `build\index.sqlite` 索引（首次运行将会自动扫描）。

**导出文本 / 贴图 / 模型 / 材质：**

```powershell
# 导出文本到 CSV（qtable 与 MonoBehaviour 需手动指定）
python tools\sp_tool.py export --raw raw --index build\index.sqlite --type text -o data\text.csv --qtable <表名,...> --mb <脚本名,...>

# 导出需翻译的文本, qtable 与 MonoBehaviour 部分需注意不要翻译变量或数值
python tools\sp_tool.py export --raw raw --index build\index.sqlite --type text -o data\text.csv --qtable SelfCallName,CorpAdventure,CorpLiveCostume,LiveStage,Music,CorpFundingCommand,CorpSponsorPertner,CorpEndingCredits,CorpBestEndCredits,CorpBestEndNames,CorpBestEndMusicCreators,Character,CorpAuditionUnitGuideline,CorpCashFlowSimple,CorpCostumeCategory,CorpFacilitySaveAdventureRead,CorpFanClass,CorpHistoryComplaintEvaluation,CorpHistoryOverallEvaluation,CorpLiveResult,CorpParameterType,LiveCheering,LiveDifficulty,LiveIncite,Lyric,LyricsMelodyBlock,SuccessGoOut --mb MonitorTextClip,LiveLyricsBlockTrack,ManagedText

# 导出贴图 / 模型 / 材质（支持 --filter 按名称或 Addressables 地址过滤）
python tools\sp_tool.py export --raw raw --index build\index.sqlite --type tex -o out\tex --filter <关键词>
python tools\sp_tool.py export --raw raw --index build\index.sqlite --type mesh,mat -o out\assets --with-tex
```

* `--type`：`text`、`tex`、`mesh`、`mat` 或 `all`（逗号分隔）
* `--fresh`：导出文本时不合并目标 CSV 中已有的译文
* `--rescan`：强制全量重新扫描 `raw` 重建索引

**导入并生成 LayeredFS 补丁：**

```powershell
python tools\sp_tool.py import --raw raw --index build\index.sqlite -i data -o build --not-check-pronoun
```

* `-i / --input`：输入文件或目录，输入目录时会自动搜索目录下的文件并导入，有多个合法 `.csv` 会按文件名顺序自动合并覆盖
* `--match-crc`：Addressables CRC-32 匹配模式（`both` / `data` / `file` / `none`，默认 `both`）
* `--not-check-pronoun`：导入时不校验译文与原文中 `$[僕]` 代词标记数量是否一致
* `--workers`：并发线程数（默认为 CPU 核心数）

### 2. `tools/build_font.py`

根据 `tools/chars.txt` 与 `fonts/` 下的字体文件生成中文字体图集并注入游戏 bundle：

```powershell
python tools\build_font.py --game-dir raw --out-dir build\fonts --font-dir fonts --target all
```

* `--target`：指定目标字体（`common`、`title00`、`title01` 或 `all`，逗号分隔）

### 3. `tools/patch_tool.py`

用于修补 `global-metadata.dat` 二进制文件中的字符串：

```powershell
python tools\patch_tool.py -b raw\romfs\Data\Managed\Metadata\global-metadata.dat -o build\romfs\Data\Managed\Metadata\global-metadata.dat -c data\metadata.csv
```

### 4. `tools/gen_mb_schemas.py`

从使用 `Il2CppDumper` 导出的 `dump.cs` 与 `raw` 中的文件推导出含字符串字段的 `MonoBehaviour` 序列化结构：

```powershell
python tools\gen_mb_schemas.py --dump Il2CppDump\dump.cs --raw raw -o tools\mb_schemas.json
```

## 鸣谢

* [ToastyBuns3939/ShinePostBeYourSlopTL_EN](https://github.com/ToastyBuns3939/ShinePostBeYourSlopTL_EN)
