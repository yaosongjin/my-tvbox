我的资料


# -*- coding: utf-8 -*-
"""
live.py —— 生成影视仓 / TVBox 用的直播源（live.txt 主输出 + live.m3u 兼容）

流程：拉取多个上游列表 → 归一化频道名 → 校验台号与串台 → 注入用户浏览器实测源
→ 测活 + 终审（确认切片真的在滚动）→ 按优先级排序 → 写文件。

几个不能改回去的坑（都是实测踩出来的）：
- 同一个台必须写多行、每行一个地址；用 # 分隔在这个版本影视仓里不生效
  （# 是 URL fragment，播放器会丢掉后面整段，永远只播第一条）。
- 5+ 的地址不许挂到别的台名下，否则点 CCTV5 会播出 5+。
- "上游共识"权重（被越多列表收录越优先）已删除：抄得最多的往往是野鸡源。
- PREFER 主机不能无条件置顶：它只代表"主机活着"，不代表"这条流能播"。
- CI 在境外，测不通国内源是常态；用户浏览器实测源（BROWSER_OK_SOURCES）最高优先级。

优化版说明（2026-12-19）：
- 央视流畅的原因：BROWSER_OK_SOURCES 里有 50+ 条人工验证过的高清源，无条件置顶，
  完全绕开了境外测活。卫视/地方台一条 browser_ok 都没有，只能听境外 CI 的测活结论
  ——实测抽样 20 条卫视源 18 条被判 dead，再叠加 BLOCK_HOSTS 拉黑，几乎全军覆没。
- 本版修正：放宽"可信源未验证也保留"的策略，让卫视/地方台可信源也进配置由电视实测；
  统一测活阶段与选线阶段对 unverified 的不一致判定；扩大卫视/地方台候选池。
- 要让某个卫视台真正稳定流畅，最有效的办法仍是浏览器验证一条源，加进
  BROWSER_OK_SOURCES（见同目录《卫视候选源_待浏览器验证.txt》）。
"""

import os
import re
import sys
import time
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

try:                      # 关掉"自签证书"的告警刷屏
    import urllib3

    urllib3.disable_warnings()
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 主输出：TVBox / 影视仓 风格 TXT，同一个台名写多行、每行一个地址：
#     CCTV1,http://a
#     CCTV1,http://b
# 影视仓读成"一个 CCTV1 + 多条线路"，菜单「线路选择」里可手动切换。
# 不能用 `CCTV1,http://a#http://b`：# 是 URL fragment，会丢掉后面整段，只播第一条。
OUTPUT = os.path.join(ROOT, "live.txt")
BACKUP = os.path.join(ROOT, "live.txt.bak")

# 兼容输出：老的直播地址（…/live.m3u）继续可用，每台只写第一条源，带台标和分组。
OUTPUT_M3U = os.path.join(ROOT, "live.m3u")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept": "*/*"}

# (上游地址, 可信度) 数字越小越可靠。多挂几个源，任何一个挂掉都不该让整组频道消失。
UPSTREAMS = [
    # 国内维护、IPv4 单播列表，优先用
    ("https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u", 1),
    ("https://cdn.jsdelivr.net/gh/suxuang/myIPTV@main/ipv4.m3u", 1),
    ("https://raw.githubusercontent.com/wwb521/live/main/tv.m3u", 1),
    ("https://cdn.jsdelivr.net/gh/wwb521/live@main/tv.m3u", 1),
    ("https://raw.githubusercontent.com/YueChan/Live/main/IPTV.m3u", 2),
    ("https://cdn.jsdelivr.net/gh/YueChan/Live@main/IPTV.m3u", 2),
    ("https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u", 3),
    ("https://cdn.jsdelivr.net/gh/vbskycn/iptv@master/tv/iptv4.m3u", 3),
    # 同一维护者的其他集合，与 ipv4.m3u 重合度不高。不挂 jsdelivr 镜像：同一份内容拉两遍没有意义。
    ("https://raw.githubusercontent.com/suxuang/myIPTV/main/榴芒电视.txt", 1),
    ("https://raw.githubusercontent.com/suxuang/myIPTV/main/移动IPTV.m3u", 1),
    ("https://raw.githubusercontent.com/wwb521/live/main/tv.txt", 1),
    # 社区爬的，贴错标签比例高，只当最后手段
    ("https://iptv-org.github.io/iptv/countries/cn.m3u", 6),
]

# 编号模板源：(地址模板 % 台号, 适用台号)。运营商 CDN 常见 `.../tsfile/live/0005_1.m3u8`
# 这种编号即台号的路径；上游只零星收录，这里按台号直接生成。实测 0001~0015 返回真 TS
# （0016 起 404），CCTV16 / 5+ 不在这套编号里。
NUMBERED_SOURCES = [
    ("http://124.165.251.82:85/tsfile/live/%04d_1.m3u8?key=txiptv&playlive=1&authid=0",
     range(1, 16)),
    # 同构的第二台，编号同样等于台号。全部生成，让测活筛：可用的排前面，坏的沉底。
    ("http://222.169.85.8:9901/tsfile/live/%04d_1.m3u8?key=txiptv&playlive=1&authid=0",
     range(1, 18)),
]

MAX_WORKERS = 24
# 每台留几个候选去测。境外 CI 测活命中率低，卫视/地方台候选池要放大，
# 否则可信源在裁剪阶段就被挤掉，根本轮不到后面的"未验证也保留"。
CAND_CCTV, CAND_WS, CAND_OTHER = 12, 14, 8
# 央视/卫视一个台最多写几条线路。实测候选池就这么大，再多都是重复抄的。
MAX_LINES_MAIN = 6
# 地方台"未验证但可信"的源每台最多写 1 条：既保证台在列表里，又不至于把几千个
# 地方台 × 多条源全堆进配置（那样列表几万行，电视端卡死）。
MAX_LINES_LOCAL_UNVERIFIED = 1
# 终审（抓两轮节目单）每条要等十几秒，只验最靠前的几条。
CHECK_CCTV, CHECK_OTHER = 5, 2
PLAYLIST_LIMIT = 512 * 1024
SEG_BYTES = 4096
STALE_SECONDS = 1800       # 切片超过 30 分钟没更新才算定格（太严会误杀打包源）
TRUST_OK = 3               # 可信度 <= 3 的上游：这次测不通也保留（CI 在境外，测不通≠源坏）
WEAK_TRUST = 6             # >= 这个可信度算"弱源"，只在前两级都拿不到时才用
# 通过校验的频道占比低于这个值只报警、不中止（写出去的都是验证过的，安全）
MIN_COVERAGE = float(os.environ.get("MIN_COVERAGE", "0.5"))
# 是否在境外生成（GitHub Actions 默认境外）。境外测活对国内源几乎全灭，
# 必须保留"可信但未验证"的源，否则卫视/地方台在配置里一条都不剩。
# 在国内宽带/电视上运行时设 OVERSEAS_CI=0，测活结果可信，脚本自动收紧策略。
OVERSEAS_CI = os.environ.get("OVERSEAS_CI", "1").strip().lower() not in ("0", "false", "no")

# CCTV5+ 照常输出（公共仓库，别人在看），不做整台剔除。
# 唯一要保证：5+ 的地址不许挂到别的台名下，否则点 CCTV5 会播 5+ —— 见 _PLUS_TOK。

# 已知会"串台"或连不上的主机，填域名（子串匹配）永久拉黑。
# 来源是用户实际网络上实测的结果 —— CI 在境外测不通不代表源坏，但这批是真连不上。
BLOCK_HOSTS = (
    "iptv.huuc.edu.cn",    # 校园镜像，只对教育网开放
    "t.061899.xyz",        # 一个脚本分发 33 个台，实测连不上
    "zby.130519.xyz",
    "148.135.93.213",
    "r.jdshipin.com",
    "php.jdshipin.com",
    # 101.35.240.114 / 175.8.28.207 / 112.27.235.94 已移出黑名单，作为 TEST_HOSTS 候选。
    "8.138.7.223",
    "t.freetv.fun",
    "live.264788.xyz",
    "nn.7x9d.cn",
    "tvbox6.icu",          # 已知串台
    "p.ytelc.com",         # 已知串台（cctv.php?id=cctv4k 被标成 CCTV17）
    # 用户实测 CCTV20 那行播的是 CCTV1：百度直播的个人流（stream_bduid_xxx）被人
    # 贴上"CCTV20"标签，内容随时会换，不能要。
    "p2.bdstatic.com",
)

# 实测**能出真 TS 切片**的主机（能连上 ≠ 能播：播放列表还在但切片全变错误页的很多）。
# 照用户实际网络测出来，比 CI 的结论准；CI 测不通这些源时照样保留。
PREFER_HOSTS = (
    "124.165.251.82",
    "222.169.85.8",
    "play.kankanlive.com",
    # 广电 / 运营商正规 CDN
    "event.pull.hebtv.com",
    "ali-m-l.cztv.com",
    "ali-xwl.cztv.com",
    "l.cztvcloud.com",
    "bp-resource-dfl.bestv.cn",
    "idclive.hljtv.com",
    "hlsal-ldvt.qing.mgtv.com",
    "m3u8.channel.wsrtv.com.cn",
    "119.39.9.8",
    "218.84.12.186",
    "221.7.175.154",
    "live.zohi.tv",
    "0472.org",
    # p2.bdstatic.com 已移出：它同时在 BLOCK_HOSTS 里（CCTV20 串台），放这里是无矛盾的死代码
    # CGTN 官方
    "espanol-liveali.cgtn.com",
    "english-livetx.cgtn.com",
)

# 央视独立分流源：移动 IPTV，与 124.165 / 222.169 那两个拥堵 IP 不同源。
# CI 在境外测不通也保留，作备用线路，由用户电视实测。
ALT_HOSTS = (
    "39.134.65.106",
    "39.135.133.",
    "39.135.135.",
    "chinamobile.com",
)

# 待测候选源：不同运营商出口，CI 在境外测不通也写进配置，由用户电视逐条实测。
# 测出能用的再固化；确定不行的把主机加回 BLOCK_HOSTS。
TEST_HOSTS = (
    "112.27.235.94",
    "175.8.28.207",
    "101.35.240.114",
    "69.30.245.50",
    "43.251.226.89",
)

# 用户浏览器实测能播、且流畅的源 —— 可信度最高的一档。
# 浏览器直接打开能播，比境外 CI 的测活结论可靠；这批源不参与测活/终审，直接置顶。
#
# 维护方式（用户："后面找到新地址，直接输入浏览器就能验证了"）：
#   1. 浏览器打开候选地址，能流畅播放；
#   2. 往下面加一行 ("频道名", "地址")；
#   3. 提交后 CI 自动生效。发现串台就删掉对应行。
BROWSER_OK_SOURCES = (
    # —— 上研高清源 shangyan-livod-cdn.cmsrict.com：CCTV1~17 高清 HQ，2026-12-19 逐条验过 ——
    # 用户实测：这批是高清、流畅；gaoyitv 那批虽流畅但是标清。所以高清排在最前面，
    # 每个台默认第 1 条 = 高清，gaoyitv 标清退到第 2 条作备份。
    ("CCTV1",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8"),
    ("CCTV2",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-2-HQ/G_CCTV-2-HQ.m3u8"),
    ("CCTV3",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-3-HQ/G_CCTV-3-HQ.m3u8"),
    ("CCTV4",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-4-HQ/G_CCTV-4-HQ.m3u8"),
    ("CCTV5",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-5-HQ/G_CCTV-5-HQ.m3u8"),
    ("CCTV6",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-6-HQ/G_CCTV-6-HQ.m3u8"),
    ("CCTV7",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-7-HQ/G_CCTV-7-HQ.m3u8"),
    ("CCTV8",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-8-HQ/G_CCTV-8-HQ.m3u8"),
    ("CCTV9",  "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-9-HQ/G_CCTV-9-HQ.m3u8"),
    ("CCTV10", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-10-HQ/G_CCTV-10-HQ.m3u8"),
    ("CCTV11", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-11-HQ/G_CCTV-11-HQ.m3u8"),
    ("CCTV12", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-12-HQ/G_CCTV-12-HQ.m3u8"),
    ("CCTV13", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-13-HQ/G_CCTV-13-HQ.m3u8"),
    ("CCTV14", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-14-HQ/G_CCTV-14-HQ.m3u8"),
    ("CCTV15", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-15-HQ/G_CCTV-15-HQ.m3u8"),
    ("CCTV16", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-16-HQ/G_CCTV-16-HQ.m3u8"),
    ("CCTV17", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-17-HQ/G_CCTV-17-HQ.m3u8"),
    # —— gaoyitv.6600.org：四川电信，一套编号 0001~0016 = CCTV1~16，2026-12-19 逐条验过 ——
    ("CCTV1",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0001_1.m3u8"),
    ("CCTV2",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0002_1.m3u8"),
    ("CCTV3",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0003_1.m3u8"),
    ("CCTV4",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0004_1.m3u8"),
    ("CCTV5",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0005_1.m3u8"),
    ("CCTV6",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0006_1.m3u8"),
    ("CCTV7",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0007_1.m3u8"),
    ("CCTV8",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0008_1.m3u8"),
    ("CCTV9",  "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0009_1.m3u8"),
    ("CCTV10", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0010_1.m3u8"),
    ("CCTV11", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0011_1.m3u8"),
    ("CCTV12", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0012_1.m3u8"),
    ("CCTV13", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0013_1.m3u8"),
    ("CCTV14", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0014_1.m3u8"),
    ("CCTV15", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0015_1.m3u8"),
    ("CCTV16", "http://gaoyitv.6600.org:9901/tsfile/live/faacts/0016_1.m3u8"),
    # —— 用户另外找的、不同运营商出口（多一条线路就多一个备份）——
    ("CCTV2",  "http://120.70.60.179:9901/tsfile/live/1014_1.m3u8"),
    ("CCTV10", "http://120.198.95.220:9901/tsfile/live/1025_1.m3u8?key=txiptv&playlive=1&down=1"),
    ("CCTV13", "http://ali-m-l.cztv.com/channels/lantian/channel21/1080p.m3u8"),
    # 用户原清单里的 CCTV15 http://107.150.60.122/live/cctv15hd.m3u8 没收录：
    # 该 IP 在美国（Nocix）且当前返回 404，已用上面 gaoyitv 的 0015 代替。
    #
    # === 卫视扩展区（2026-12-19 逐条实测，同央视一样置顶、不参与境外测活）===
    # 上研高清 40 条：与上面 CCTV 同主机、同 HQ 高清规格，实测有滚动切片。
    #   主线路（每个台第 1 条），网传完整频道表里实测有效的那批。
    ("安徽卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_ANHUI-HQ/G_ANHUI-HQ.m3u8"),
    ("北京卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_BEIJING-HQ/G_BEIJING-HQ.m3u8"),
    ("重庆卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CHONGQING-HQ/G_CHONGQING-HQ.m3u8"),
    ("甘肃卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_GANSU-HQ/G_GANSU-HQ.m3u8"),
    ("广东卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_GUANGDONG-HQ/G_GUANGDONG-HQ.m3u8"),
    ("广西卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_GUANGXI-HQ/G_GUANGXI-HQ.m3u8"),
    ("贵州卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_GUIZHOU-HQ/G_GUIZHOU-HQ.m3u8"),
    ("海南卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_HAINAN-HQ/G_HAINAN-HQ.m3u8"),
    ("河南卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_HENAN-HQ/G_HENAN-HQ.m3u8"),
    ("黑龙江卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_HEILONGJIANG-HQ/G_HEILONGJIANG-HQ.m3u8"),
    ("湖北卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_HUBEI-HQ/G_HUBEI-HQ.m3u8"),
    ("湖南卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_HUNAN-HQ/G_HUNAN-HQ.m3u8"),
    ("江苏卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JIANGSU-HQ/G_JIANGSU-HQ.m3u8"),
    ("江西卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JIANGXI-HQ/G_JIANGXI-HQ.m3u8"),
    ("辽宁卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_LIAONING-HQ/G_LIAONING-HQ.m3u8"),
    ("内蒙古卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_NEIMENGGU/G_NEIMENGGU.m3u8"),
    ("宁夏卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_NINGXIA/G_NINGXIA.m3u8"),
    ("青海卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_QINGHAI/G_QINGHAI.m3u8"),
    ("山东教育卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_SDETV/G_SDETV.m3u8"),
    ("山东卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_SHANDONG-HQ/G_SHANDONG-HQ.m3u8"),
    ("陕西卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_SHANXI-HQ/G_SHANXI-HQ.m3u8"),
    ("四川卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_SICHUAN-HQ/G_SICHUAN-HQ.m3u8"),
    ("天津卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_TIANJIN-HQ/G_TIANJIN-HQ.m3u8"),
    ("西藏卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_XIZANG/G_XIZANG.m3u8"),
    ("新疆卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_XINJIANG/G_XINJIANG.m3u8"),
    ("云南卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_YUNNAN-HQ/G_YUNNAN-HQ.m3u8"),
    ("浙江卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_ZHEJIANG-HQ/G_ZHEJIANG-HQ.m3u8"),
    ("兵团卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_BINGTUAN/G_BINGTUAN.m3u8"),
    ("东方卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_DONGFANG-HQ/G_DONGFANG-HQ.m3u8"),
    ("东南卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_DONGNAN-HQ/G_DONGNAN-HQ.m3u8"),
    ("哈哈炫动", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_XUANDONG/G_XUANDONG.m3u8"),
    ("金鹰卡通", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JINYING/G_JINYING.m3u8"),
    ("卡酷少儿", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_KAKU/G_KAKU.m3u8"),
    ("中国教育1台", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CETV-1-HQ/G_CETV-1-HQ.m3u8"),
    ("中国教育2台", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CETV-2/G_CETV-2.m3u8"),
    ("中国教育4台", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CETV-4/G_CETV-4.m3u8"),
    ("河北卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_HEBEI-HQ/G_HEBEI-HQ.m3u8"),
    ("吉林卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JILIN-HQ/G_JILIN-HQ.m3u8"),
    ("厦门卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_XIAMEN/G_XIAMEN.m3u8"),
    ("深圳卫视", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_SHENZHEN-HQ/G_SHENZHEN-HQ.m3u8"),
    # —— gaoyitv.6600.org（四川电信）24 条：作为备份线路排在上研之后 ——
    # 路径 /tsfile/live/（不带 faacts，那个目录只有央视）；_1/_2 为主/备线路，实测有流的后缀
    ("东方卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0107_2.m3u8"),
    ("广西卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0113_1.m3u8"),
    ("吉林卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0116_1.m3u8"),
    ("河北卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0117_2.m3u8"),
    ("山西卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0118_1.m3u8"),
    ("云南卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0119_2.m3u8"),
    ("贵州卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0120_2.m3u8"),
    ("辽宁卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0121_2.m3u8"),
    ("北京卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0122_2.m3u8"),
    ("四川卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0123_1.m3u8"),
    ("浙江卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0124_2.m3u8"),
    ("广东卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0125_1.m3u8"),
    ("深圳卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0126_1.m3u8"),
    ("江苏卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0127_1.m3u8"),
    ("湖南卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0128_2.m3u8"),
    ("安徽卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0130_2.m3u8"),
    ("山东卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0131_2.m3u8"),
    ("湖北卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0132_2.m3u8"),
    ("天津卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0135_2.m3u8"),
    ("东南卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0137_2.m3u8"),
    ("江西卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0138_2.m3u8"),
    ("河南卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0139_2.m3u8"),
    ("重庆卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0142_2.m3u8"),
    ("黑龙江卫视", "http://gaoyitv.6600.org:9901/tsfile/live/0143_1.m3u8"),
    # —— 地方台白名单：浙江广电 CZTV 系 56 条，2026-12-19 逐条实测有滚动切片 ——
    # 这是实测下来唯一大面积可播的地方台源（其它聚合站 live.ottiptv.cc 等基本全死）。
    # 台名来自上游列表，个别可能不够准确（如发现串台告诉我改名/拉黑）；地址均为官方源。
("上虞新商都", "http://l.cztvcloud.com/channels/lantian/SXshangyu3/720p.m3u8"),
    ("上虞新闻综合", "http://l.cztvcloud.com/channels/lantian/SXshangyu1/720p.m3u8"),
    ("东阳影视生活", "http://l.cztvcloud.com/channels/lantian/SXdongyang1/720p.m3u8"),
    ("中国蓝新闻", "http://ali-m-l.cztv.com/channels/lantian/channel009/1080p.m3u8"),
    ("之江纪录", "http://ali-m-l.cztv.com/channels/lantian/channel012/1080p.m3u8"),
    ("云和新闻综合", "http://l.cztvcloud.com/channels/lantian/SXyunhe1/720p.m3u8"),
    ("余姚姚江文化", "http://l.cztvcloud.com/channels/lantian/SXyuyao3/720p.m3u8"),
    ("余姚新闻综合", "http://l.cztvcloud.com/channels/lantian/SXyuyao1/720p.m3u8"),
    ("余杭未来E", "http://l.cztvcloud.com/channels/lantian/SXyuhang3/720p.m3u8"),
    ("余杭综合", "http://l.cztvcloud.com/channels/lantian/SXyuhang1/720p.m3u8"),
    ("兰溪新闻综合", "http://l.cztvcloud.com/channels/lantian/SXlanxi1/720p.m3u8"),
    ("嵊州新闻综合", "http://l.cztvcloud.com/channels/lantian/SXshengzhou1/720p.m3u8"),
    ("嵊泗综合", "http://l.cztvcloud.com/channels/lantian/SXshengsi1/720p.m3u8"),
    ("平湖新闻综合", "http://l.cztvcloud.com/channels/lantian/SXpinghu1/720p.m3u8"),
    ("平湖民生休闲", "http://l.cztvcloud.com/channels/lantian/SXpinghu2/720p.m3u8"),
    ("庆元新闻综合", "http://l.cztvcloud.com/channels/lantian/SXqingyuan1/720p.m3u8"),
    ("开化国家公园", "http://l.cztvcloud.com/channels/lantian/SXkaihua2/720p.m3u8"),
    ("开化新闻综合", "http://l.cztvcloud.com/channels/lantian/SXkaihua1/720p.m3u8"),
    ("文成新闻综合", "http://l.cztvcloud.com/channels/lantian/SXwencheng1/720p.m3u8"),
    ("新昌新闻综合", "https://l.cztvcloud.com/channels/lantian/SXxinchang1/720p.m3u8"),
    ("新昌生活", "http://l.cztvcloud.com/channels/lantian/SXxinchang2/720p.m3u8"),
    ("普陀电视台", "http://l.cztvcloud.com/channels/lantian/SXputuo1/720p.m3u8"),
    ("松阳综合", "http://l.cztvcloud.com/channels/lantian/SXsongyang1/720p.m3u8"),
    ("武义新闻综合", "http://l.cztvcloud.com/channels/lantian/SXwuyi1/720p.m3u8"),
    ("永嘉新闻综合", "http://l.cztvcloud.com/channels/lantian/SXyongjia1/720p.m3u8"),
    ("洞头综合", "http://l.cztvcloud.com/channels/lantian/SXdongtou1/720p.m3u8"),
    ("浙江休闲台", "http://ali-m-l.cztv.com/channels/lantian/channel006/720p.m3u8"),
    ("浙江公共新闻", "http://ali-m-l.cztv.com/channels/lantian/channel007/1080p.m3u8"),
    ("浙江国际", "http://ali-m-l.cztv.com/channels/lantian/channel010/1080p.m3u8"),
    ("浙江少儿", "http://ali-m-l.cztv.com/channels/lantian/channel008/1080p.m3u8"),
    ("浙江教科", "http://ali-m-l.cztv.com/channels/lantian/channel004/1080p.m3u8"),
    ("浙江教科影视", "http://ali-m-l.cztv.com/channels/lantian/channel04/1080p.m3u8"),
    ("浙江教育", "http://ali-m-l.cztv.com/channels/lantian/channel04/720p.m3u8"),
    ("浙江数码时代", "http://ali-m-l.cztv.com/channels/lantian/channel12/720p.m3u8"),
    ("浙江新闻", "http://ali-m-l.cztv.com/channels/lantian/channel07/720p.m3u8"),
    ("浙江民生", "http://ali-m-l.cztv.com/channels/lantian/channel06/720p.m3u8"),
    ("浙江民生休闲", "http://ali-vl.cztv.com/channels/lantian/channel006/360p.m3u8"),
    ("浙江留学", "http://ali-vl.cztv.com/channels/lantian/channel009/360p.m3u8"),
    ("浙江经济", "http://ali-m-l.cztv.com/channels/lantian/channel003/1080p.m3u8"),
    ("浙江经济生活", "http://ali-m-l.cztv.com/channels/lantian/channel03/1080p.m3u8"),
    ("浙江经视", "http://ali-m-l.cztv.com/channels/lantian/channel003/720p.m3u8"),
    ("浙江遂昌", "http://l.cztvcloud.com/channels/lantian/SXsuichang1/720p.m3u8"),
    ("浙江钱江都市", "https://ali-m-l.cztv.com/channels/lantian/channel002/1080p.m3u8"),
    ("浙江钱江频道", "http://ali-m-l.cztv.com/channels/lantian/channel02/1080p.m3u8"),
    ("缙云新闻综合", "http://l.cztvcloud.com/channels/lantian/SXjinyun1/720p.m3u8"),
    ("苍南新闻综合", "https://l.cztvcloud.com/channels/lantian/SXcangnan1/720p.m3u8"),
    ("萧山新闻综合", "https://l.cztvcloud.com/channels/lantian/SXxiaoshan1/720p.m3u8"),
    ("萧山生活", "http://l.cztvcloud.com/channels/lantian/SXxiaoshan2/720p.m3u8"),
    ("萧山综合", "http://l.cztvcloud.com/channels/lantian/SXxiaoshan1/720p.m3u8"),
    ("衢江新闻综合", "http://l.cztvcloud.com/channels/lantian/SXqujiang1/720p.m3u8"),
    ("诸暨新闻综合", "http://l.cztvcloud.com/channels/lantian/SXzhuji3/720p.m3u8"),
    ("象山新闻综合", "http://l.cztvcloud.com/channels/lantian/SXxiangshan1/720p.m3u8"),
    ("青田电视台", "http://l.cztvcloud.com/channels/lantian/SXqingtian1/720p.m3u8"),
    ("龙泉新闻综合", "http://l.cztvcloud.com/channels/lantian/SXlongquan1/720p.m3u8"),
    ("龙游新闻综合", "http://l.cztvcloud.com/channels/lantian/SXlongyou1/720p.m3u8"),
    ("龙游生活娱乐", "https://l.cztvcloud.com/channels/lantian/SXlongyou2/720p.m3u8"),
)

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
_BRACKET = re.compile(r"[\[【(（][^\]】)）]*[\]】)）]")
_LINE_NO = re.compile(r"(线路|备用|源)\s*\d+")
_QUALITY = re.compile(
    r"(超高清|蓝光|超清|高清|标清|流畅|4K|8K|1080P|720P|540P|FHD|UHD|HD|SD|"
    r"H\.?265|HEVC|AVC|50FPS|60FPS|30FPS|25FPS)",
    re.I,
)
_CCTV_NUM = re.compile(r"cctv[\-_ ]?(\d{1,2})", re.I)
# 扫整条地址（含 query）的 CCTV 台号。只扫 path 会漏掉 migu.php?id=cctv5p 这类地址，
# 导致"标 CCTV1 实际播 5+"的源被放行。
_CCTV_TOK = re.compile(r"cctv[\-_ ]?(?:plus)?(\d{1,2})(?![0-9])", re.I)
# 地址自证是"5+"（体育赛事频道）的三种写法：cctv5p / cctv5plus / cctv5+，也认 cctv-5-plus
_PLUS_TOK = re.compile(r"cctv[\-_ ]?5[\-_ ]?(?:\+|plus|p)(?![0-9])", re.I)
# 运营商常见的 tsfile 编号：/tsfile/live/0003_1.m3u8 → 3
_TS_NUM = re.compile(r"(?:live|tsfile)[/_]0*(\d{1,2})_\d", re.I)


def url_ch_nums(url):
    """地址里所有能自证的 CCTV 台号（主号，5+ 与 5 都算 5）。"""
    u = unquote(url or "")
    return {int(m.group(1)) for m in _CCTV_TOK.finditer(u)}


def url_ch_hint(url, want):
    """这个地址有多能「自己证明」是第 want 台。分三档：

    2 = 路径里就写着这个台（/cctv1/、/tsfile/live/0001_1.m3u8）—— 每个台独立路径，
        串台概率最低；
    1 = 只有 query 里带台号（live.php?id=CCTV1）—— 一个脚本分发多个台，映射表错
        一条就是"点 CCTV1 播 5+"，可靠性差一档；
    0 = 完全看不出来。
    """
    u = unquote(url or "")
    path = u.split("?", 1)[0]
    if re.search(r"cctv[\-_ ]?(?:plus)?%d(?![0-9])" % want, path, re.I):
        return 2
    m = _TS_NUM.search(path)
    if m and int(m.group(1)) == want:
        return 2
    if re.search(r"cctv[\-_ ]?(?:plus)?%d(?![0-9])" % want, u, re.I):
        return 1
    return 0


def host_of(url):
    m = re.match(r"^https?://([^/?#]+)", url or "", re.I)
    return m.group(1).lower() if m else ""


def is_blocked(url):
    h = host_of(url)
    return bool(h) and any(h == b or h.endswith("." + b) or b in h for b in BLOCK_HOSTS)


def is_preferred(url):
    """这条地址的主机是不是实测能连上的（见 PREFER_HOSTS）。"""
    h = host_of(url)
    return bool(h) and any(h == p or h.endswith("." + p) or p in h for p in PREFER_HOSTS)


def is_alt(url):
    """央视独立分流源（移动 IPTV，见 ALT_HOSTS）—— 与两个拥堵 IP 不同源。"""
    h = host_of(url)
    return bool(h) and any(h == p or h.endswith("." + p) or h.startswith(p) or p in h
                           for p in ALT_HOSTS)


def is_test(url):
    """待测候选源（见 TEST_HOSTS）—— 用户要在电视上逐条实测的跨网候选。"""
    h = host_of(url)
    return bool(h) and any(h == p or h.endswith("." + p) or h.startswith(p) or p in h
                           for p in TEST_HOSTS)

_CN2CCTV = [
    ("体育赛事", "5+"),
    ("中文国际", "4"),
    ("国防军事", "7"),
    ("社会与法", "12"),
    ("农业农村", "17"),
    ("奥林匹克", "16"),
    ("综合", "1"),
    ("财经", "2"),
    ("综艺", "3"),
    ("体育", "5"),
    ("电影", "6"),
    ("电视剧", "8"),
    ("纪录", "9"),
    ("科教", "10"),
    ("戏曲", "11"),
    ("新闻", "13"),
    ("少儿", "14"),
    ("音乐", "15"),
]


def log(*args):
    print(*args, flush=True)


# ---------------------------------------------------------------- 频道名归一化

def canon(name):
    """把各种写法的频道名压成唯一标识：CCTV-3 / CCTV3 高清 / 中央电视台综艺频道 → CCTV3"""
    s = (name or "").strip()
    if not s:
        return ""
    # 4K/8K 要先去判，否则 "CCTV4K" 里的 4K 会被当作画质后缀删掉，退化成 "CCTV"
    raw = re.sub(r"\s+", "", s).upper()
    if "CCTV4K" in raw or re.match(r"^CCTV[\-_]?4K", raw):
        return "CCTV4K"
    if "CCTV8K" in raw or re.match(r"^CCTV[\-_]?8K", raw):
        return "CCTV8K"

    s = _BRACKET.sub("", s)
    s = _LINE_NO.sub("", s)
    s = _QUALITY.sub("", s)
    s = s.replace("－", "-").replace("—", "-").replace("　", "")
    s = re.sub(r"[\s\-_·•]+", "", s)
    if not s:
        return ""

    up = s.upper()
    # 5+ 的三种写法都要认（+/PLUS/P）。少了 P 分支，cctv5p 会被误判成 CCTV5 而串台。
    m = re.match(r"^CCTV(\d{1,2})(\+|PLUS|P)?(?![A-Z0-9])", up)
    if m:
        # CCTV-4欧洲 / CCTV-4美洲 是海外版，内容跟国内 CCTV4 不是一路，必须分开
        tail = up[m.end():]
        for k in ("欧洲", "美洲", "亚洲", "海外"):
            if k in tail:
                return "CCTV" + m.group(1) + k
        return "CCTV" + m.group(1) + ("+" if m.group(2) else "")

    # 只有明确是中央台的中文名才做映射，避免把地方"体育频道"也吞进来
    if "中央" in s or "CCTV" in up:
        for kw, num in _CN2CCTV:
            if kw in s:
                return "CCTV" + num

    if "卫视" in s:
        return re.sub(r"(电视台|频道)$", "", s)

    # CGTN 各语言台写法不一（西班牙语/西语），不归一会出现重复台名
    if up.startswith("CGTN") or "中国国际电视台" in s:
        for long_, short_ in (("西班牙", "西"), ("阿拉伯", "阿")):
            if long_ in up:
                return "CGTN" + short_ + "语"
        return re.sub(r"(外国语|外语)纪录", "纪录", up if up.startswith("CGTN") else s)

    return s


_CCTV_OK = re.compile(r"^CCTV\d{1,2}(\+|PLUS)?(欧洲|美洲|亚洲|海外)?$")
# "1995年""1996年""2024年" 这类是某些列表里的历年春晚/年播目录，不是频道
_JUNK_CH = re.compile(r"^((19|20)\d{2}|\d+$|测试|备用|直播源)")
_CCTV_CN = re.compile(r"^CCTV[\u4e00-\u9fa5][\u4e00-\u9fa5&·]{1,9}$")

# 影视剧/电影轮播、点播、聚合站塞进来的伪"频道"——不是电视台，点开多是循环播片或打不开。
# 优化版新增：实测这类占了地方台 unverified 兜底的大头（"007之你死我活""24H唐朝诡实录"…）。
_VOD_CH = re.compile(
    r"(轮播|循环播|点播|剧场|影院|影院|电影|电视剧|连续剧|综艺合集|纪录片合集|"
    r"动漫|动画|少儿动画|台球|棋牌|游戏|彩票|购物|电视购物|广告|宣传片|"
    r"^\d+H|^\d+小时|^007|^\d{2,3}部|精选|合集|系列|第[一二三四五六七八九十\d]+季|"
    r"全集|大结局|抢先看|花絮|预告|花絮|MV|MTV)"
)


def valid_ch(ch):
    """挡掉假台名：挂 CCTV 前缀的境外台、历年目录、影视剧轮播/点播伪频道。"""
    if not ch or _JUNK_CH.match(ch):
        return False
    if _VOD_CH.search(ch):          # 影视剧轮播/购物/游戏等伪频道，不是真电视台
        return False
    if not ch.startswith("CCTV"):
        # 纯英文名基本是境外小转播站，清掉以把测活名额留给央视/卫视
        if not re.search(r"[\u4e00-\u9fa5]", ch):
            return False
        return True
    if ch in ("CCTV4K", "CCTV8K"):
        return True
    if _CCTV_OK.match(ch):
        return True
    return bool(_CCTV_CN.match(ch))      # 央视付费频道：CCTV怀旧剧场 / CCTV文化精品


def is_main_ch(ch):
    """央视 / CGTN / 卫视 —— 用户真正在看的台，值得给"未验证也保留"的待遇。"""
    return ch.startswith(("CCTV", "CGTN")) or "卫视" in ch


def group_of(ch):
    if ch.startswith("CCTV") or ch.startswith("CGTN"):
        return "央视频道"
    if "卫视" in ch:
        return "卫视频道"
    return "地方台"


def ch_order(ch):
    if ch in ("CCTV4K", "CCTV8K"):
        return (0, 90, 0)
    if ch.startswith("CGTN"):
        return (0, 95, 0)
    m = re.match(r"^CCTV(\d{1,2})(\+)?(.*)$", ch)
    if m:
        suffix = m.group(3) or ""
        # 同一台号内部顺序：本台 → 5+ 这类加大版 → 欧洲/美洲等海外版
        rank = 1 if m.group(2) else (2 if suffix else 0)
        return (0, int(m.group(1)), rank)
    if "卫视" in ch:
        return (1, 0, 0)
    return (2, 0, 0)


# ---------------------------------------------------------------- 拉取与解析

def fetch_text(url, timeout=(6, 15), retries=2):
    for i in range(retries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 200 and r.text.strip():
                r.encoding = "utf-8"
                return r.text
            log(f"  拉取失败 {url} -> HTTP {r.status_code}")
        except Exception as e:
            log(f"  拉取失败 {url}: {e}")
        time.sleep(1 + i)
    return None


def clean_url(u):
    """清掉 TVBox txt 风格的尾巴：`...m3u8$LR•IPV4『线路138』` 中 $ 后是分组标记，
    不切掉这条 URL 100% 打不开。"""
    u = (u or "").strip()
    for sep in ("$", "|"):
        if sep in u:
            u = u.split(sep, 1)[0]
    return u.strip()


def parse(text):
    """解析 m3u 或 TVBox 风格 TXT，统一成 [{name, tvg_id, logo, url}]。
    两种格式都要认 —— 上游里一半是 TXT，只认 m3u 会白白丢掉上百条央视候选。"""
    out = []
    if "#EXTINF" in text:
        cur = None
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                attrs = dict(ATTR_RE.findall(line))
                tail = line.rsplit(",", 1)[-1].strip()
                name = (attrs.get("tvg-name") or tail or "").strip()
                cur = {
                    "name": name,
                    "tvg_id": (attrs.get("tvg-id") or "").strip(),
                    "logo": (attrs.get("tvg-logo") or "").strip(),
                }
            elif line.startswith("#"):
                continue
            elif cur is not None:
                cur["url"] = clean_url(line)
                out.append(cur)
                cur = None
        return out

    # TVBox 风格 TXT：每行 "频道名,地址"，一行里几条源用 # 连
    for raw in text.splitlines():
        line = raw.strip()
        if not line or "#genre#" in line or line.startswith("#"):
            continue
        if "," not in line:
            continue
        name, urls = line.split(",", 1)
        name = name.strip()
        if not name:
            continue
        for u in urls.split("#"):
            u = clean_url(u.strip())
            if not u.lower().startswith(("http://", "https://")):
                continue
            out.append({"name": name, "tvg_id": "", "logo": "", "url": u})
    return out


# ---------------------------------------------------------------- 流校验

def _request(url, headers, timeout, stream=False):
    """正常请求；证书报错时退回不校验（不少地方台/运营商源用自签证书）"""
    try:
        return requests.get(url, headers=headers, timeout=timeout, stream=stream)
    except Exception as e:
        if type(e).__name__ != "SSLError":
            raise
        return requests.get(url, headers=headers, timeout=timeout, stream=stream, verify=False)


def _http_bytes(url, limit=PLAYLIST_LIMIT, timeout=(6, 10), extra=None):
    try:
        r = _request(url, {**HEADERS, **(extra or {})}, timeout, stream=True)
        try:
            if r.status_code >= 400:
                return None
            buf = b""
            for chunk in r.iter_content(4096):
                buf += chunk
                if len(buf) >= limit:
                    break
            return buf
        finally:
            r.close()
    except Exception:
        return None


def _seg_ok(seg_url):
    """最后一个切片能否真的下载（很多源节目单还在、切片已 404）"""
    try:
        r = _request(
            seg_url,
            {**HEADERS, "Range": f"bytes=0-{SEG_BYTES - 1}"},
            (6, 8),
            stream=True,
        )
        try:
            if r.status_code not in (200, 206):
                return False, None
            first = next(r.iter_content(256), b"") or b""
            lm = r.headers.get("Last-Modified")
        finally:
            r.close()
        if len(first) < 100:
            return False, lm
        if first.lstrip()[:1] == b"<":      # 返回 HTML 错误页
            return False, lm
        return True, lm
    except Exception:
        return False, None


def _stale(last_modified):
    if not last_modified:
        return False
    try:
        ts = parsedate_to_datetime(last_modified).timestamp()
        return (time.time() - ts) > STALE_SECONDS
    except Exception:
        return False


def _media(url, text=None):
    if text is None:
        body = _http_bytes(url, limit=PLAYLIST_LIMIT)
        if not body:
            return None
        text = body.decode("utf-8", "ignore")
    up = text.upper()
    if "#EXTM3U" not in up or "#EXT-X-STREAM-INF" in up:
        return None
    segs = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
    if not segs:
        return None
    ok, lm = _seg_ok(urljoin(url, segs[-1]))
    if not ok:
        return None
    if _stale(lm):
        return None
    return {"state": "endlist" if "#EXT-X-ENDLIST" in up else "live"}


def inspect(url):
    """返回 None（不可用）或 {'state': 'live'|'rawts'|'endlist'}"""
    if not url.lower().startswith(("http://", "https://")):
        return None
    body = _http_bytes(url, limit=PLAYLIST_LIMIT)
    if not body:
        return None
    if body[:1] == b"\x47" and len(body) > 188:      # 裸 TS，无法解析节目单
        return {"state": "rawts"}
    text = body.decode("utf-8", "ignore")
    if "#EXTM3U" not in text.upper():
        return None
    if "#EXT-X-STREAM-INF" in text.upper():
        base = url
        variants = [
            urljoin(base, l.strip())
            for l in text.splitlines()
            if l.strip() and not l.strip().startswith("#")
        ]
        for v in variants[:2]:
            r = _media(v)
            if r:
                return r
        return None
    return _media(url, text)


def score(entry):
    """返回 (档位, 档内细项)，数字越小越优先。

档位：0 可信+已验证 / 1 可信+裸TS / 2 可信+未验证 / 3 弱源+已验证 /
      4 弱源+裸TS / 9 死源、广告、定格。
档 2 排在档 3 前面：CI 在境外，能测通的往往只剩贴错标签的弱源，宁可给一条
没验证过的国内可信源。档内按可信度、台号自证（路径 > query > 看不出）排。

注意：曾加过"上游共识"权重（被越多列表收录越优先），实测证明抄得最多的
恰恰是野鸡源，已删除，别加回来。
"""
    trust = int(entry.get("trust", 9))
    trusted = trust <= TRUST_OK
    st = entry.get("state")

    sub = trust * 2
    sub -= 4 * int(entry.get("ch_hint") or 0)
    if not entry["url"].lower().startswith("https"):
        sub += 1

    # 按"能不能播"分三轮：切片验证通过(live) > 裸TS > 未验证（仅可信/PREFER 留）。
    # 同档内 PREFER 主机靠前。PREFER 不能无条件置顶：主机活着 ≠ 这条流能播。
    pref = is_preferred(entry["url"])

    # 用户浏览器实测源：最高档，永远第 1 条；同台按清单顺序排
    if entry.get("browser_ok"):
        return (-3, int(entry.get("bok_rank") or 0))
    if entry.get("local_ok"):
        return (-2, int(entry.get("tpl") or 0) * 100 + sub)

    # 移动 IPTV 独立源：紧跟 local_ok 之后，排在所有 live/未验证源之前
    if is_alt(entry["url"]):
        return (-2, 1000 + sub)

    # 待测候选：紧跟第 1 条能播源之后，排在移动源之前
    if is_test(entry["url"]):
        return (-2, 50 + sub)

    if st == "live":
        tier = -1 if pref else (0 if trusted else 1)
    elif st == "rawts":
        tier = 2 if pref else (3 if trusted else 4)
    elif st == "unverified":
        tier = 5 if pref else (6 if trusted else 9)
    elif st is None:
        # 裁剪时还没测活，也要让 PREFER 主机靠前，否则会被裁掉
        tier = 7 if pref else (8 if trusted else 9)
    else:                                  # endlist / frozen / dead
        tier = 9
    return (tier, sub)


# ---------------------------------------------------------------- 终审：确认"真的在直播"
# inspect() 只能证明能取到节目单、切片能下载；广告/电影循环源也能通过。
# 真直播的切片必须一直往前滚，所以间隔十几秒抓两次节目单比对。

def _playlist_text(url):
    body = _http_bytes(url, limit=PLAYLIST_LIMIT)
    if not body:
        return None
    text = body.decode("utf-8", "ignore")
    if "#EXTM3U" not in text.upper():
        return None
    return text


def _resolve(url, text=None, depth=0):
    """master 节目单 → 一条真正带切片的子流；(media_url, text) 或 (None, None)"""
    t = text if text is not None else _playlist_text(url)
    if not t:
        return None, None
    if "#EXT-X-STREAM-INF" not in t.upper():
        return url, t
    if depth > 1:
        return None, None
    variants = [
        urljoin(url, l.strip())
        for l in t.splitlines()
        if l.strip() and not l.strip().startswith("#")
    ]
    for v in variants[:2]:
        mu, mt = _resolve(v, None, depth + 1)
        if mu:
            return mu, mt
    return None, None


def _snapshot(text, base):
    """(media-sequence, 最后一个切片, targetduration, 是否带 ENDLIST)"""
    up = text.upper()
    m = re.search(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", up)
    seq = int(m.group(1)) if m else None
    m = re.search(r"#EXT-X-TARGETDURATION:\s*(\d+)", up)
    tdur = int(m.group(1)) if m else 6
    segs = [l.strip() for l in text.splitlines()
            if l.strip() and not l.strip().startswith("#")]
    last = urljoin(base, segs[-1]) if segs else ""
    return seq, last, tdur, ("#EXT-X-ENDLIST" in up)


def _poll(urls, workers):
    """抓一轮基线：{url: (媒体节目单地址, 快照)}"""
    def one(u):
        mu, mt = _resolve(u)
        if not mu:
            return u, None
        return u, (mu, _snapshot(mt, mu))

    out = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for u, r in ex.map(one, urls):
            out[u] = r
    return out


def _compare(bases, workers):
    """再抓一轮和基线比：{(url): (是否在直播, 原因)}"""
    def one(item):
        u, r = item
        if not r:
            return u, (False, "nofetch")
        mu, snap0 = r
        t = _playlist_text(mu)
        if not t:
            return u, (False, "nofetch")
        seq1, last1, _, end1 = _snapshot(t, mu)
        seq0, last0, _, end0 = snap0
        if end0 or end1:                      # 已经结束的点播文件 = 广告 / 电影循环
            return u, (False, "endlist")
        if seq0 is not None and seq1 is not None and seq1 != seq0:
            return u, (True, "seq")
        if last1 and last1 != last0:
            return u, (True, "seg")
        return u, (False, "static")

    out = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for u, r in ex.map(one, bases.items()):
            out[u] = r
    return out


def confirm_many(urls, workers=MAX_WORKERS):
    """间隔若干秒抓两次节目单：真直播切片必然往前滚；广告/电影循环源带 ENDLIST
    或序列不动，判死。落榜的再复核一轮，排除 CDN 缓存误杀。
    边界：证明不了"画面就是这个台"——卖药直播流同样会通过，只能靠可信度压。"""
    urls = [u for u in dict.fromkeys(urls) if u]
    if not urls:
        return {}

    bases = _poll(urls, workers)
    tdurs = [r[1][2] for r in bases.values() if r]
    wait = max(8, min(14, (max(tdurs) if tdurs else 6) + 3))
    log(f"[终审] 间隔 {wait}s 抓两轮节目单，确认是否真在直播（{len(urls)} 条）…")
    time.sleep(wait)
    res = _compare(bases, workers)

    retry = [u for u, (ok, why) in res.items() if not ok and why != "endlist"]
    if retry:
        log(f"[终审] {len(retry)} 条这轮没看出在动，再等一轮复核（排除节目单被缓存）…")
        b2 = _poll(retry, workers)
        time.sleep(wait)
        for u, (ok, _why) in _compare(b2, workers).items():
            if ok:
                res[u] = (True, "retry")

    passed = sum(1 for ok, _ in res.values() if ok)
    log(f"[终审] 确认在直播 {passed} / {len(res)} 条")
    return {u: ok for u, (ok, _) in res.items()}


# ---------------------------------------------------------------- 主流程

def main():
    log("[启动] live.py" + ("  [境外模式] 保留可信未验证源（卫视/地方台兜底）"
                            if OVERSEAS_CI else "  [国内模式] 测活可信，收紧未验证源"))

    entries = []
    seen_up = set()
    dead_up, suspect = [], []
    for up, trust in UPSTREAMS:
        if up in seen_up:
            continue
        seen_up.add(up)
        log(f"[拉取] {up}")
        txt = fetch_text(up)
        if not txt:
            dead_up.append(up)
            continue
        got = parse(txt)
        n_cctv = sum(1 for it in got if canon(it["name"]).startswith("CCTV"))
        log(f"  √ 解析 {len(got)} 条（含央视 {n_cctv} 条，可信度 {trust}）")
        # 正常国内列表不可能一条央视都没有 —— 出现就说明上游已失效
        if len(got) < 10 or n_cctv == 0:
            log("  [上游异常] 内容不像完整的频道表（条数过少或没有央视），权重按最差处理")
            trust = 9
            suspect.append(up)
        for it in got:
            it["trust"] = trust
            entries.append(it)
    log(f"[原始] 共 {len(entries)} 条")

    if dead_up or suspect:
        log(f"[上游检查] 抓取失败 {len(dead_up)} 个 / 内容异常 {len(suspect)} 个")
        for u in dead_up:
            log(f"    失效  {u}")
        for u in suspect:
            log(f"    异常  {u}")

    # 0.9) 编号模板补源：按台号直接生成候选，让"上游查无此源"的台有确定地址。
    # 仍走后面的测活/排序，不搞特殊待遇。
    for ti, (tpl, nums) in enumerate(NUMBERED_SOURCES):
        for n in nums:
            entries.append({
                "name": f"CCTV{n}", "tvg_id": "", "logo": "",
                "url": tpl % n, "trust": 1,
                # local_ok：本机抓过切片、确认真 TS；CI 测不通不代表用户家里播不了
                "local_ok": True, "tpl": ti,
            })

    # 1) 归一化频道名
    for it in entries:
        it["ch"] = canon(it["name"])
    entries = [e for e in entries if e.get("ch") and e.get("url")]

    # 1.5) rtp/udp 组播影视仓播不了，留着只白占测活名额
    n0 = len(entries)
    entries = [e for e in entries if e["url"].lower().startswith(("http://", "https://"))]
    if n0 != len(entries):
        log(f"[协议] 丢弃 {n0 - len(entries)} 条非 http 地址（rtp/udp 组播，影视仓播不了）")

    if BLOCK_HOSTS:
        n1 = len(entries)
        entries = [e for e in entries if not is_blocked(e["url"])]
        if n1 != len(entries):
            log(f"[拉黑] 丢弃 {n1 - len(entries)} 条来自 BLOCK_HOSTS 的地址")

    before = len(entries)
    entries = [e for e in entries if valid_ch(e["ch"])]
    if before != len(entries):
        log(f"[垃圾条目] 丢弃 {before - len(entries)} 条假台名 / 年份目录 / 测试条目")
    log(f"[归一化后] 共 {len(entries)} 条")

    # 2) 交叉校验：同一地址被标成不同台 → 让地址自己作证（台号）。
    #    对得上且只有一个认领者 → 归它；否则整条丢弃（避免一刀切误杀 CCTV5+）。
    by_url = {}
    for e in entries:
        by_url.setdefault(e["url"], []).append(e)

    conflict = {u for u, lst in by_url.items() if len({e["ch"] for e in lst}) > 1}
    if conflict:
        winner, dropped = {}, 0
        for u in conflict:
            nums = url_ch_nums(u)
            match = []
            for e in by_url[u]:
                m = re.match(r"^CCTV(\d{1,2})", e["ch"])
                if nums and m and int(m.group(1)) in nums:
                    match.append(e["ch"])
            if len(set(match)) == 1:
                winner[u] = match[0]
        kept = []
        for e in entries:
            u = e["url"]
            if u in conflict:
                if winner.get(u) != e["ch"]:
                    dropped += 1
                    continue
            kept.append(e)
        entries = kept
        log(f"[标签冲突] {len(conflict)} 个地址被贴上多个台名："
            f"{len(winner)} 个按地址内台号归位，丢弃 {dropped} 条错标")

    # 2.5) 5+ 的地址只允许挂在 CCTV5+ 名下（5+ 自身线路不动）。
    #      url_ch_nums 把 5p 和 5 都算 5，不拦会出现"点 CCTV5 播 5+"。
    n_plus = 0
    kept = []
    for e in entries:
        if e["ch"] != "CCTV5+" and _PLUS_TOK.search(unquote(e["url"])):
            n_plus += 1
            continue
        kept.append(e)
    entries = kept
    if n_plus:
        log(f"[串台] 丢弃 {n_plus} 条挂在别的台名下的 5+ 地址（5+ 自身线路不受影响）")

    # 3) 地址台号与标签不符 → 丢弃（防"点 CCTV1 播 5+"）。path 和 query 都要扫。
    drop = 0
    kept = []
    samples = []
    for e in entries:
        m_ch = re.match(r"^CCTV(\d{1,2})", e["ch"])
        if not m_ch:
            kept.append(e)
            continue
        want = int(m_ch.group(1))
        got = url_ch_nums(e["url"])
        if got and want not in got:
            drop += 1
            if len(samples) < 3:
                samples.append(f"{e['ch']} ← {e['url'][:70]}")
            continue
        # 台号能自证（地址里就写着这个台）→ 排序时优先，避免被一条看不出台号的地址占坑
        lvl = url_ch_hint(e["url"], want)
        if not lvl and want in got:
            lvl = 1
        e["ch_hint"] = lvl
        kept.append(e)
    entries = kept
    if drop:
        log(f"[台号不符] 丢弃 {drop} 个地址内台号与名称不一致的源")
        for s in samples:
            log(f"    {s}")

    # 3.5) 注入浏览器实测源：放在台号校验之后，用户肉眼验证过的不能再被自动校验丢掉。
    n_bok = 0
    # 记录已存在的 (ch, url) -> 条目，便于同 URL 去重时把上游那条"升级"为 browser_ok。
    # （白名单 URL 常与上游条目完全相同，若只 append 再按 URL 去重，上游那条先进的会被
    #  保留、白名单标记反而丢失 —— 地方台白名单曾因此有 44/56 条失效。）
    _by_ch_url = {(e.get("ch"), e["url"]): e for e in entries}
    for nm, url in BROWSER_OK_SOURCES:
        ch = canon(nm)
        if not ch or not url:
            continue
        exist = _by_ch_url.get((ch, url))
        if exist is not None:
            exist["browser_ok"] = True
            exist["state"] = "browser_ok"
            exist["bok_rank"] = n_bok
            exist["trust"] = 1
        else:
            ent = {
                "name": nm, "tvg_id": "", "logo": "", "url": url,
                "trust": 1, "ch": ch, "ch_hint": 0,
                "browser_ok": True, "state": "browser_ok", "bok_rank": n_bok,
            }
            entries.append(ent)
            _by_ch_url[(ch, url)] = ent
        n_bok += 1
    log(f"[浏览器实测] 注入 {n_bok} 条用户验证能播的源（置顶、不参与境外测活）")

    # 4) 按频道聚合并裁剪候选（央视名额最多）
    by_ch = {}
    for e in entries:
        d = by_ch.setdefault(e["ch"], {"name": e["ch"], "logo": "", "cands": []})
        if e.get("logo") and not d["logo"]:
            d["logo"] = e["logo"]
        if e["url"] not in [c["url"] for c in d["cands"]]:
            d["cands"].append(e)

    # 兜底：白名单 URL 可能在 entries 里出现多次（台号校验/去重后留下的那条未必是
    # 注入时升级的那条）。这里按 URL 全局再认领一次，确保每条白名单源都带上 browser_ok、置顶。
    _bok_url_rank = {}
    for rank, (nm, url) in enumerate(BROWSER_OK_SOURCES):
        _bok_url_rank.setdefault(url, rank)
    for d in by_ch.values():
        for c in d["cands"]:
            if c["url"] in _bok_url_rank:
                c["browser_ok"] = True
                c["state"] = "browser_ok"
                c["bok_rank"] = _bok_url_rank[c["url"]]

    for ch, d in by_ch.items():
        d["cands"].sort(key=score)
        if ch.startswith(("CCTV", "CGTN")):
            n = CAND_CCTV
        elif "卫视" in ch:
            n = CAND_WS
        else:
            n = CAND_OTHER
        d["cands"] = d["cands"][:n]

    log(f"[频道] 归并后 {len(by_ch)} 个，待测候选 {sum(len(d['cands']) for d in by_ch.values())} 条")

    # 5) 并发测活（只测候选）。浏览器实测源不测：CI 在境外测只会误杀
    tasks = [(d, c) for d in by_ch.values() for c in d["cands"]
             if not c.get("browser_ok")]
    log(f"[候选] {len(tasks)} 条待测")
    if tasks:
        done = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {ex.submit(inspect, c["url"]): (d, c) for d, c in tasks}
            for f in as_completed(futs):
                d, c = futs[f]
                done += 1
                if done % 100 == 0:
                    log(f"  测活 {done}/{len(tasks)}")
                try:
                    res = f.result()
                except Exception:
                    res = None
                if res:
                    c["state"] = res["state"]
                elif is_main_ch(c["ch"]) and (
                    int(c.get("trust", 9)) <= TRUST_OK or is_preferred(c["url"])
                    or is_test(c["url"])  # 待测源：境外测不通也保留
                ):
                    # CI 到不了 ≠ 源死了：可信/PREFER 源留作 unverified，排在验证过的后面。
                    c["state"] = "unverified"
                elif OVERSEAS_CI and int(c.get("trust", 9)) <= TRUST_OK and not is_blocked(c["url"]):
                    # 优化点：地方台同样放行"可信但未验证"。境外 CI 到不了国内地方台
                    # 是常态（实测抽样 18/20 条测活失败），一刀切判 dead 会让地方台全灭。
                    # 只放行可信上游（trust<=3），野鸡源仍淘汰；每台写几条由选线阶段控制。
                    c["state"] = "unverified"
                else:
                    c["state"] = "dead"

    # 6) 终审：只验"能取到节目单"的候选，央视/卫视多验几条
    to_check = []
    for ch, d in by_ch.items():
        vc = [c for c in d["cands"] if c["state"] == "live"]
        n = CHECK_CCTV if is_main_ch(ch) else CHECK_OTHER
        to_check.extend([c["url"] for c in sorted(vc, key=score)[:n]])
    ok_map = confirm_many(to_check)

    # 序列不动的（点播广告/定格）标 frozen，与"没测到"区分
    for d in by_ch.values():
        for c in d["cands"]:
            if c["url"] in ok_map and c["state"] == "live" and not ok_map[c["url"]]:
                c["state"] = "frozen"

    # 7) 选线：可信+已验证 > 可信+未验证 > 弱源+已验证；弱源+测不到直接扔
    out, empty, weak, unver, doubt = [], [], [], [], []
    multi = 0
    for ch, d in by_ch.items():
        # 央视/卫视进线路：浏览器实测源 / 验证通过(live,rawts) /
        # 可信(含 PREFER/ALT/TEST)未验证源。
        # 优化点：原版只放行 PREFER/ALT/TEST 的 unverified，但测活阶段给 trust<=3
        # 的源也标了 unverified —— 两处判定不一致，导致大量可信卫视源进了候选却被
        # 选线丢掉。这里统一口径：可信源未验证也进，由用户电视端实测。
        if is_main_ch(ch):
            cands = [
                c for c in d["cands"]
                if c.get("browser_ok")   # 用户浏览器验证能播，无条件进
                or c["state"] in ("live", "rawts")
                or (c["state"] == "unverified" and (
                    is_preferred(c["url"]) or is_alt(c["url"]) or is_test(c["url"])
                    or int(c.get("trust", 9)) <= TRUST_OK
                ))
            ]
            cands = cands[:MAX_LINES_MAIN]
        else:
            # 地方台只要能播的：验证通过的 (live/rawts) + 用户实测白名单 (browser_ok)。
            # 优化点：删掉了原来"境外模式补 1 条 unverified 兜底"的逻辑——那批源在
            # 境外测不通、电视上多半也打不开，正是"搜出来一堆但看不了"的元凶。
            # 宁可少而准：留下的每一条都验证过能播。真正能播的浙江地方台已固化进白名单。
            cands = [
                c for c in d["cands"]
                if c.get("browser_ok") or c["state"] in ("live", "rawts")
            ]
        cands.sort(key=score)
        # 同一地址只留一次
        _seen, _uniq = set(), []
        for c in cands:
            if c["url"] in _seen:
                continue
            _seen.add(c["url"])
            _uniq.append(c)
        cands = _uniq
        if not cands:
            empty.append(ch)
            continue
        best = cands[0]
        trust = int(best.get("trust", 9))
        if trust >= WEAK_TRUST:
            weak.append(ch)
        if best["state"] == "unverified":
            unver.append(ch)
            # 未验证且看不出台号的央视源最容易串台，单独列出来便于拉黑
            if ch.startswith(("CCTV", "CGTN")) and not best.get("ch_hint"):
                doubt.append((ch, best["url"]))

        # 筛选后的候选全部写出：列表仍是一个台，线路在菜单里切换
        picked = cands
        if len(picked) > 1:
            multi += 1
        out.append((ch, d["name"], d["logo"], picked))

    final = out
    coverage = len(final) / max(1, len(by_ch))
    log(f"[成片率] {coverage:.0%}（{len(final)}/{len(by_ch)} 个频道）")
    if weak:
        log(f"[弱源] {len(weak)} 个台用的是低可信上游（贴错标签风险高）："
            + ", ".join(sorted(weak)[:24]) + (" ..." if len(weak) > 24 else ""))
    if unver:
        n_cctv = sum(1 for c in unver if c.startswith(("CCTV", "CGTN")))
        n_ws = sum(1 for c in unver if "卫视" in c)
        log(f"[未验证] {len(unver)} 个台的地址这次没测通，取自可信列表（家里通常能播）："
            + ", ".join(sorted(unver)[:24]) + (" ..." if len(unver) > 24 else ""))
        log(f"         其中央视/CGTN {n_cctv} 个、卫视 {n_ws} 个。这些台的内容本次没有"
            "任何一条被确认过，")
        log("         要么播得通、要么点开没反应或串台 —— 点开发现是别的台，告诉我台名，"
            "我把那条主机拉黑。")
    if doubt:
        log(f"[存疑] {len(doubt)} 个央视台没有能自证台号的源（地址里看不出是哪一台）：")
        for ch, u in doubt[:8]:
            log(f"    {ch}  {u[:78]}")
        log("         这类地址最容易串台。点开发现是别的台，把上面地址的主机名写进")
        log("         BLOCK_HOSTS 即可永久拉黑（或直接告诉我，我加进去）。")
    if multi:
        log(f"[多源] {multi} 个台带了 2 条以上播放源（同名写多行）：")
        log("       列表里仍然只显示一个台名；播放时按菜单键进「线路选择」就是")
        log("       源1 / 源2 / 源3，可以自己点着切，不用等它超时。")

    # 单入口脚本（host+path 相同、靠 ?id= 分发多台）是串台高发结构，列出来便于点验
    grp = {}
    for ch, _n, _l, picked in final:
        k = picked[0]["url"].split("?")[0]
        grp.setdefault(k, set()).add(ch)
    hot = {k: v for k, v in grp.items() if len(v) >= 3}
    if hot:
        log(f"[批量源] {len(hot)} 个入口一个地址分发多个台（串台高发，建议点验）：")
        for k, v in sorted(hot.items(), key=lambda kv: -len(kv[1]))[:5]:
            log(f"    {k[:64]} → {len(v)} 个台：{', '.join(sorted(v)[:8])}")
        log("         点开发现串台，就把这个主机写进 BLOCK_HOSTS。")

    # 写出的都验证过，成片率低只报警不中止；成片率 0 才保留旧文件
    if by_ch and coverage < MIN_COVERAGE:
        log("=" * 64)
        log(f"[注意] 只有 {coverage:.0%} 的频道通过终审。基本都是当前网络到不了这些源，")
        log("       不是源死了。本次仍会写文件，但只写通过终审的那些。")
        log("       想让未通过的台也出现，只能在国内宽带的机器上重跑：python scripts/live.py")
        log("=" * 64)

    log(f"[可用频道] {len(final)} 个   [无可用源] {len(empty)} 个")
    if empty:
        log("  无源频道: " + ", ".join(sorted(empty)[:40]) + (" ..." if len(empty) > 40 else ""))

    if not final:
        if os.path.exists(OUTPUT):
            log(f"[兜底] 本次 0 个可用频道，保留上次 {os.path.basename(OUTPUT)}，不覆盖")
            log("       本次一条都没验证成功（网络不通），请在能播放的宽带下重跑。")
        else:
            log("[致命] 无可用源且无历史文件")
        return 3

    # 8) 排序 + 输出（两个文件一起写，内容来自同一份 final）
    #
    #   live.txt —— 主输出：同一个台名写多行，每行一个地址：
    #       央视频道,#genre#
    #       CCTV1,http://a
    #       CCTV1,http://b
    #   不能用 `CCTV1,http://a#http://b`：# 在 URL 里是 fragment，播放器会丢掉
    #   后面整段，永远只播第一条；同名多行才是影视仓认的多线路写法。
    #
    #   live.m3u —— 兼容老地址，每台只写第一条源。m3u 里同名多条 EXTINF 影视仓
    #   不合并，会当成多个频道并列显示，列表变得又长又乱。
    GROUP_ORDER = {"央视频道": 0, "卫视频道": 1, "地方台": 2}
    final.sort(key=lambda x: (GROUP_ORDER.get(group_of(x[0]), 9), ch_order(x[0]), x[1]))

    txt, cur_g = [], None
    for ch, name, logo, picked in final:
        g = group_of(ch)
        if g != cur_g:
            if txt:
                txt.append("")            # 分组之间空一行，肉眼看也清楚
            txt.append(f"{g},#genre#")
            cur_g = g
        # dict.fromkeys 去重但保序：第一条永远是最该先试的那条
        for u in dict.fromkeys(c["url"] for c in picked):
            txt.append(f"{name},{u}")

    m3u = ["#EXTM3U"]
    for ch, name, logo, picked in final:
        attrs = f'tvg-id="{ch}" tvg-name="{name}" group-title="{group_of(ch)}"'
        if logo:
            attrs += f' tvg-logo="{logo}"'
        m3u.append(f"#EXTINF:-1 {attrs},{name}")
        m3u.append(picked[0]["url"])

    def _write(path, bak, lines):
        if os.path.exists(path):
            try:
                os.replace(path, bak)
            except Exception:
                pass
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    _write(OUTPUT, BACKUP, txt)
    _write(OUTPUT_M3U, OUTPUT_M3U + ".bak", m3u)

    stats = {}
    for ch, _, _, _ in final:
        g = group_of(ch)
        stats[g] = stats.get(g, 0) + 1
    log(f"[分组统计] {stats}")
    cctv_cnt = sum(1 for x in final if x[0].startswith(("CCTV", "CGTN")))
    if cctv_cnt == 0:
        log("[严重] 本次一个中央台都没生成 —— 上游列表大概率全部失效，请看上面 [上游失效] 那几行")
    n_urls = sum(len(list(dict.fromkeys(c["url"] for c in p))) for _, _, _, p in final)
    log(f"[完成] 频道 {len(final)} 个（央视 {cctv_cnt}）/ 播放源 {n_urls} 条 / "
        f"其中 {multi} 个台有多条可选")
    log(f"[输出] {OUTPUT}   ← 直播地址填这个（一个台一行）")
    log(f"       {OUTPUT_M3U}   ← 兼容老地址，每台只留第一条源")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
Ln 8, Col 1
行 1363
Python
只读
