# TapeCircle

TapeCircle 是面向 X Layer 社区的聊天、社区运营和链上工具平台。群成员可以从一条消息打开经校验的电路网站，查找 Test1 藏品与网表，也可以把社区短视频分享回群聊。群主可按链上资产设置成员资格。

[线上体验](https://tapecircle.space/) · [评审 Demo](./TapeCircle-Accelerate-Demo.mp4) · [完整项目源码](./TapeCircle-Accelerate-Source.zip)

## 使用场景

- **群聊与社区。** 团队在群里交换电路网站、NFT 和视频，成员从卡片打开内容。公开社区动态为新成员提供可浏览的入口。
- **链上身份与资产。** 成员验证已连接的钱包地址，再按网络查看资产或核验入群条件。在 TapeOut 页按 Test1 编号查图片、稀有度和 NAND，点开可继续查阅网表。
- **社交分发。** 创作者可以用自己的 TapeRelay 空间发布视频。公开短视频链接支持游客播放，也可以分享回社区。
- **社区运营。** 群主以 X Layer 上的代币及 NFT 持仓设定资格，为项目活动、会员社区和创作者运营提供可复用入口。

## TapeOut Accelerate 参赛期新增

| 功能 | 评审可复现的操作 | TapeOut 与 X Layer |
| --- | --- | --- |
| 群聊 DeWEB 卡片 | 在群聊发出电路网站链接，看到校验状态，点「群内打开」 | 站内识别 TapeKit 链接并读取公开 DeWEB 元数据。示例为 X Layer 的 `1415.2.265.tape` |
| Test1 编号查找 | 在 Test1 稀有度页输入 `3811`，打开图片、稀有度、NAND 和网表入口。市场编号搜索也支持查看未上架藏品资料 | X Layer（chain ID 196）TapeCode-Test1 合约 `0x0e91460d6823c711643e650a9a4c0cc21de41614` |
| 短视频分发 | 复制公开视频链接，在社区或群聊打开预览，游客可在短视频页播放 | TapeRelay 容器的媒体存储与读取，站内使用链接和预览串联 |

## 用户与商业模式

早期服务 TapeOut 开发者、Test1 持有人、NFT 社区群主，以及在 X Layer 发布内容的项目与商家。通过生态群演示、项目共创、公开内容链接和社区活动触达。成员回访群聊、资产变化和新内容，群主在同一处组织活动和核验成员资格。

计划对群主和商家提供运营工具订阅，优先验证会员规则管理、活动分发和小店管理。普通成员可以使用基础聊天和公开浏览。订阅收入是待验证的商业计划。

## V289 · TapeGit 大项目自动分包

在 [TapeGit 发布页](https://tapecircle.space/tapeout?section=tapegit) 选择文件夹、ZIP 或文件。一次最多选择 8192 个文件，解压后合计最多 64 MiB，ZIP 文件本身最多 80 MiB。

更新已有项目时只上传改动。较大的项目会按 Git 对象自动分包，最后合并为一次提交。单个文件压缩打包后仍需放入一个 8.4 MB 的链上包。发布前请检查文件列表、预计费用和钱包确认次数，大项目可能需要多次确认。

## V288 · TapeGit 合并确认

发布前可以看到写入操作数、预计确认次数和费用。钱包在 X Layer 支持合并时，默认使用「钱包合并」，同一批的 6 项操作可以一次确认。大项目可能分成多批。

钱包不支持合并时，默认逐笔确认。若容器支持批量调用，也可手动选择「容器合并」。这种方式每批另收合并费，发布前会显示合并费和预计总费用。所有方式都需要网络费，实际金额以钱包提示为准。中途取消后，保留原页面，点「检查进度与费用」即可核对剩余操作。

## V287 · 在浏览器里发布代码

[TapeGit 简易版](https://tapecircle.space/tapeout?section=tapegit)支持在浏览器里选择文件夹、ZIP 或文件，本地检查后预览变更和网络费。更新时只提交有变化的文件，保留其他文件。请自行复核敏感信息，链上发布的内容会永久公开。

本次也修复了公开版在登录后加载配置时可能出现的错误。

## 运行评审源码

下载并解压 `TapeCircle-Accelerate-Source.zip`，切换到其中的 `TapeCircle` 目录。需要 Python 3.11 或以上。

从原始源码包构建时，依次应用 [V286 界面和视频补丁](./TapeCircle-V286-UI-YouTape.patch)、[V287 TapeGit 补丁](./TapeCircle-V287-TapeGit.patch)、[V288 合并确认补丁](./TapeCircle-V288-TapeGit.patch) 和 [V289 自动分包补丁](./TapeCircle-V289-TapeGit.patch)，再按 V287 补丁开头的步骤构建前端。已构建过 V288 的用户只需应用 V289 补丁。

```sh
python -m pip install -r requirements-wallet.txt -r requirements-auth.txt -r requirements-media.txt
python server.py --port 8765 --data-dir localdata
```

打开 [本地入口](http://127.0.0.1:8765/)，选择本地演示账号 `builder` 体验聊天和社区。Test1 详情、外部 NFT 市场和 DeWEB 等公开资料通过各自网络服务读取。视频演示包含本地测试账号操作。

```sh
python -m unittest discover -s tests -p "test_accelerate_wallets.py"
python -m unittest discover -s tests -p "test_v7_http.py"
```

### 代码导航

- [identity.py](./identity.py) 核对地址控制权，维护钱包关联与网络记录。
- [chain_runtime.py](./chain_runtime.py) 管理网络、资产读取和交易准备。
- [test1_lookup.py](./test1_lookup.py) 读取 TapeCode-Test1 稀有度和网表信息。
- [deweb.py](./deweb.py) 解析 TapeKit 地址，校验 DeWEB 内容。
- [test_accelerate_wallets.py](./test_accelerate_wallets.py) 使用测试地址验证登录、关联、签名归属与防重放。

## English summary

TapeCircle is a community workspace for X Layer users. Members chat, share verified DeWEB pages, browse TapeCode-Test1 art and netlists, and watch community videos. Community owners use on-chain balances and NFT ownership to define membership. During TapeOut Accelerate, we added in-chat DeWEB previews and opening, token-number discovery for Test1, and TapeRelay-backed short-video sharing with guest playback. We plan to reach TapeOut builders and NFT communities through shared content and community pilots, and validate paid tools for organizers and merchants.

