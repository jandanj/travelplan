#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 spots.json + images/ 构建成单文件、离线可开的景点勾选页。

用法：
    python3 tools/build_spots.py
        读 travel-plan/data/spots.json，图片按 spot.image.file 相对 JSON 所在目录解析，
        转 WebP（质量 80、最大宽 1100px）后内嵌，输出 travel-plan/spots-v1.html。

    python3 tools/build_spots.py --data /path/spots.json --images /path/images --out /tmp/x.html
    python3 tools/build_spots.py --check        # 只校验数据，不写文件

页面超过 6 MB 时会自动逐级降低 WebP 质量重压，不减少卡片；未安装 Pillow 时退回原图内嵌并告警。
产物不依赖 CDN、字体或任何外部请求。
"""

import argparse
import base64
import io
import json
import sys
from datetime import date
from html import escape
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # 允许无 Pillow 环境兜底
    Image = None

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = ROOT / "travel-plan" / "data" / "spots.json"
DEFAULT_OUT = ROOT / "travel-plan" / "spots-v1.html"
MAX_PAGE_BYTES = 9 * 1024 * 1024
MAX_IMAGE_WIDTH = 1000
QUALITY_STEPS = (75, 70, 64, 58)

THEMES = ("冰雪", "人文", "夜景", "美食", "自然")
CROWD_RANK = {"低": 1, "中": 2, "高": 3}
CROWD_CLASS = {"低": "low", "中": "mid", "高": "high"}
CONF_CLASS = {"高": "high", "中": "mid", "低": "low"}
MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".avif": "image/avif",
}
REQUIRED = (
    "id", "name", "city", "district", "address", "category", "tags",
    "summary", "why", "good_for", "bad_for", "dimensions",
    "winter_note", "tips", "image", "xiaohongshu",
)
REQUIRED_OFF = ("id", "name", "city", "category", "status", "status_source")
DIMS = ("fame", "fun", "duration", "cost", "crowd")
STATUS_LABEL = {"open": "", "closed": "冬季关闭", "not_applicable": "不适用（不滑雪）"}


def esc(value):
    return escape("" if value is None else str(value), quote=True)


def num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def int_text(value):
    return "{:,.0f}".format(num(value, 0))


def money(value):
    n = int(round(num(value, 0)))
    return "免费" if n == 0 else "¥" + "{:,}".format(n)


def ticket_known(value):
    return value is not None and str(value).strip() != ""


def ticket_text(value):
    return money(value) if ticket_known(value) else "票价待核实"


def hours_text(value):
    h = num(value, 0)
    return "{:g} 小时".format(h)


def fmt_dot(iso):
    parts = str(iso or "").split("-")
    return ".".join(parts) if len(parts) == 3 else str(iso or "")


def day_span(start, end):
    try:
        d1 = date.fromisoformat(str(start))
        d2 = date.fromisoformat(str(end))
    except ValueError:
        return ""
    days = (d2 - d1).days + 1
    if days <= 0:
        return ""
    return "{} 天 {} 晚".format(days, days - 1)


def stars(score):
    n = max(0, min(5, int(round(num(score, 0)))))
    return (
        '<span class="stars" aria-hidden="true"><b>{}</b><i>{}</i></span>'
        '<span class="visually-hidden">{} 分，满分 5 分</span>'
    ).format("★" * n, "☆" * (5 - n), n)


def resolve_image(base, rel):
    p = Path(str(rel))
    return p if p.is_absolute() else Path(base) / p


_IMAGE_CACHE = {}


def image_uri(base, rel, quality):
    """按质量转 WebP 并内嵌；缺图直接中止，避免任何占位图混进正式页。"""
    path = resolve_image(base, rel)
    if not path.is_file():
        raise SystemExit("图片缺失，构建中止：" + str(path))
    key = (str(path), quality)
    if key in _IMAGE_CACHE:
        return _IMAGE_CACHE[key]
    if Image is None:
        print("  ! 未安装 Pillow，图片未转 WebP：" + path.name, file=sys.stderr)
        mime = MIME.get(path.suffix.lower(), "image/jpeg")
        uri = "data:{};base64,{}".format(
            mime, base64.b64encode(path.read_bytes()).decode("ascii")
        )
    else:
        with Image.open(path) as im:
            im = im.convert("RGB")
            if im.width > MAX_IMAGE_WIDTH:
                height = round(im.height * MAX_IMAGE_WIDTH / im.width)
                resample = getattr(Image, "Resampling", Image).LANCZOS
                im = im.resize((MAX_IMAGE_WIDTH, height), resample)
            buffer = io.BytesIO()
            im.save(buffer, "WEBP", quality=quality, method=6)
        uri = "data:image/webp;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    _IMAGE_CACHE[key] = uri
    return uri


def validate(data, image_base):
    errors, warnings = [], []
    if not isinstance(data, dict):
        return ["spots.json 顶层必须是 JSON 对象"], warnings
    meta = data.get("meta")
    if not isinstance(meta, dict):
        errors.append("缺少 meta 对象")
        meta = {}
    for key in ("area", "startdate", "backdate", "people"):
        if key not in meta:
            errors.append("meta 缺少字段 " + key)
    if not day_span(meta.get("startdate"), meta.get("backdate")):
        warnings.append("meta 日期无法解析，页头将不显示天数")
    cities = data.get("cities")
    if not isinstance(cities, list) or not cities:
        errors.append("cities 必须是非空数组")
        cities = []
    spots = data.get("spots")
    if not isinstance(spots, list) or not spots:
        errors.append("spots 必须是非空数组")
        spots = []
    seen = set()
    for index, spot in enumerate(spots):
        if not isinstance(spot, dict):
            errors.append("spots[{}] 不是对象".format(index))
            continue
        label = str(spot.get("id") or "spots[{}]".format(index))
        status = str(spot.get("status") or "open")
        if status not in STATUS_LABEL:
            errors.append("{} 的 status 只能是 open / closed / not_applicable".format(label))
        if label in seen:
            errors.append("id 重复：" + label)
        seen.add(label)
        if cities and spot.get("city") not in cities:
            errors.append("{} 的 city「{}」不在 cities 列表里".format(label, spot.get("city")))
        if status != "open":
            for key in REQUIRED_OFF:
                if not spot.get(key):
                    errors.append("{} 缺少字段 {}".format(label, key))
            if not (spot.get("status_reason") or spot.get("status_note")):
                errors.append("{} 缺少 status_reason / status_note".format(label))
            continue
        for key in REQUIRED:
            if key not in spot:
                errors.append("{} 缺少字段 {}".format(label, key))
        dims = spot.get("dimensions") or {}
        for key in DIMS:
            if key not in dims:
                errors.append("{} 的 dimensions 缺少 {}".format(label, key))
        ticket = (dims.get("cost") or {}).get("ticket")
        if ticket is not None and not isinstance(ticket, (int, float)):
            errors.append("{} 的 ticket 必须是数字或 null".format(label))
        if ticket is not None and num(ticket, -1) < 0:
            errors.append("{} 的 ticket 不能为负数".format(label))
        posts = (spot.get("xiaohongshu") or {}).get("posts") or []
        if not posts:
            warnings.append("{} 没有任何小红书证据，口碑区会留空".format(label))
        elif len(posts) < 2:
            warnings.append("{} 证据少于 2 条，卡片只显示 1 条".format(label))
        search = spot.get("search_engine_evidence")
        if search:
            results = search.get("results") or []
            if not 3 <= len(results) <= 5:
                warnings.append("{} 的搜索结果 {} 条，建议 3–5 条".format(label, len(results)))
            for result in results:
                if not (result.get("title") and result.get("url")):
                    errors.append("{} 的搜索结果缺少 title / url".format(label))
        platform = spot.get("platform_evidence")
        if platform:
            for key in ("label", "checked_at", "sources"):
                if not platform.get(key):
                    errors.append("{} 的 platform_evidence 缺少 {}".format(label, key))
            reviews_total = 0
            for source in platform.get("sources") or []:
                if not (source.get("platform") and source.get("poi_url")):
                    errors.append("{} 的平台来源缺少 platform / poi_url".format(label))
                reviews_total += len(source.get("reviews") or [])
            if not 2 <= reviews_total <= 3:
                warnings.append("{} 的平台评论 {} 条，建议 2–3 条".format(label, reviews_total))
        image_file = (spot.get("image") or {}).get("file")
        if not image_file:
            errors.append("{} 缺少 image.file".format(label))
        elif not resolve_image(image_base, image_file).is_file():
            errors.append("{} 的图片不存在：{}".format(label, image_file))
    return errors, warnings


def render_card(spot, image_base, quality):
    sid = esc(spot["id"])
    dims = spot["dimensions"]
    fame = int(round(num((dims.get("fame") or {}).get("score"), 0)))
    fun = int(round(num((dims.get("fun") or {}).get("score"), 0)))
    hours = num((dims.get("duration") or {}).get("hours"), 0)
    raw_ticket = (dims.get("cost") or {}).get("ticket")
    ticket_known_flag = ticket_known(raw_ticket)
    ticket = num(raw_ticket, 0) if ticket_known_flag else 0
    cost_attr = ' data-cost="{}"'.format(int(round(ticket))) if ticket_known_flag else ""
    crowd = dims.get("crowd") or {}
    level = str(crowd.get("level") or "中")
    crowd_rank = CROWD_RANK.get(level, 2)
    crowd_cls = CROWD_CLASS.get(level, "mid")
    xhs = spot.get("xiaohongshu") or {}
    posts = xhs.get("posts") or []
    conf_value = str(xhs.get("confidence") or "中")
    confidence_html = '<span class="conf conf-{}">置信度 {}</span>'.format(
        CONF_CLASS.get(conf_value, "mid"), esc(conf_value)
    )
    image = spot.get("image") or {}
    img_credit = "图片：" + esc(image.get("source") or "—")
    if image.get("credit"):
        img_credit += " · " + esc(image.get("credit"))
    if image.get("source_url"):
        img_credit += (
            ' · <a class="evi-link" href="{}" target="_blank" rel="noopener noreferrer">图源 ↗</a>'
        ).format(esc(image.get("source_url")))

    tags = ['<span class="tag tag-cat">{}</span>'.format(esc(spot.get("category")))]
    tags += ['<span class="tag">{}</span>'.format(esc(t)) for t in spot.get("tags") or []]

    evidence_status = str(spot.get("evidence_status") or "")
    evidence_pending = evidence_status not in ("", "ok")
    if evidence_status == "平台口碑":
        conclusion_text = "平台口碑已收录（携程/去哪儿），评论为原文摘录"
        verdict_label = "平台口碑"
        verdict_badge = ""
        tags.append('<span class="tag tag-platform">平台口碑</span>')
        conf_html = ""
    elif evidence_status == "平台口碑不足":
        conclusion_text = "平台口碑待补，当前依据官方公开信息"
        verdict_label = "平台口碑"
        verdict_badge = '<span class="badge-pending">平台口碑不足</span>'
        tags.append('<span class="tag tag-pending">平台口碑不足</span>')
        conf_html = ""
    elif evidence_status == "搜索引擎收录":
        conclusion_text = "小红书口碑待补，当前依据官方 / 平台信息"
        verdict_label = "搜索引擎收录"
        verdict_badge = '<span class="badge-search">搜索引擎收录</span>'
        tags.append('<span class="tag tag-search">搜索引擎收录</span>')
        conf_html = confidence_html
    elif evidence_pending:
        conclusion_text = "小红书口碑待补，当前依据官方 / 平台信息"
        verdict_label = "小红书口碑"
        verdict_badge = '<span class="badge-pending">口碑待补</span>'
        tags.append('<span class="tag tag-pending">口碑待补</span>')
        conf_html = confidence_html
    else:
        conclusion_text = xhs.get("conclusion")
        verdict_label = "小红书口碑"
        verdict_badge = ""
        conf_html = confidence_html

    platform = spot.get("platform_evidence") or {}
    platform_html = ""
    if platform.get("sources"):
        shown = 0
        source_blocks = []
        for source in platform["sources"]:
            reviews_html = []
            for review in source.get("reviews") or []:
                if shown >= 3:
                    break
                shown += 1
                reviews_html.append(
                    '<li class="rv-item"><p class="rv-text">{text}</p>'
                    '<p class="rv-meta"><span>{author}</span><span>{date}</span>'
                    '<span>评分 {rating}</span>'
                    '<a class="evi-link" href="{url}" target="_blank" rel="noopener noreferrer">原文 ↗</a>'
                    "</p></li>".format(
                        text=esc(review.get("text")),
                        author=esc(review.get("author")),
                        date=esc(review.get("date")),
                        rating=esc(review.get("rating")),
                        url=esc(review.get("url")),
                    )
                )
            if not reviews_html:
                continue
            head_bits = [
                '<a class="src-name" href="{}" target="_blank" rel="noopener noreferrer">{}</a>'.format(
                    esc(source.get("poi_url")), esc(source.get("platform"))
                )
            ]
            if source.get("rating") not in (None, ""):
                head_bits.append("<span>评分 {}</span>".format(esc(source.get("rating"))))
            if source.get("review_count") not in (None, ""):
                head_bits.append("<span>{} 条点评</span>".format(esc(source.get("review_count"))))
            source_blocks.append(
                '<div class="src-block"><p class="src-head">{}</p>'
                '<ul class="rv-list">{}</ul></div>'.format(
                    "".join(head_bits), "".join(reviews_html)
                )
            )
        if source_blocks:
            meta = " · ".join(
                bit
                for bit in (
                    platform.get("label"),
                    "核验 " + platform.get("checked_at") if platform.get("checked_at") else "",
                )
                if bit
            )
            platform_html = (
                '<div class="platform-block"><h3>平台口碑'
                '<span class="h3-sub">携程/去哪儿</span></h3>'
                '<p class="platform-note">公开页面抓取，未登录；评论为原文摘录</p>'
                '<p class="platform-meta">{}</p>{}</div>'
            ).format(esc(meta), "".join(source_blocks))

    search = spot.get("search_engine_evidence") or {}
    search_items = []
    for result in (search.get("results") or [])[:5]:
        search_items.append(
            '<li class="search-item">'
            '<a class="search-title" href="{url}" target="_blank" rel="noopener noreferrer">{title}</a>'
            '<p class="search-snippet">{snippet}</p>'
            '<p class="search-meta">第 {position} 条结果</p></li>'.format(
                url=esc(result.get("url")),
                title=esc(result.get("title")),
                snippet=esc(result.get("snippet")),
                position=esc(result.get("position")),
            )
        )
    search_html = ""
    if search_items:
        search_meta = " · ".join(
            bit
            for bit in (
                search.get("engine"),
                "查询：" + search.get("query") if search.get("query") else "",
                "核验 " + search.get("checked_at") if search.get("checked_at") else "",
            )
            if bit
        )
        search_html = (
            '<div class="search-block"><h3>搜索引擎收录'
            '<span class="h3-sub">非站内口碑</span></h3>'
            '<p class="search-label">{}</p>'
            '<p class="search-note">{}</p>'
            '<ul class="search-list">{}</ul></div>'
        ).format(esc(search_meta), esc(search.get("note") or "DuckDuckGo 收录，未验证帖子正文"),
                 "".join(search_items))
    layer_items = []
    for layer in spot.get("second_layer") or []:
        layer_link = ""
        if layer.get("url"):
            layer_link = (
                '<a class="evi-link" href="{}" target="_blank" rel="noopener noreferrer">'
                "查看来源 ↗</a>"
            ).format(esc(layer.get("url")))
        layer_items.append(
            '<li class="layer-item"><p class="layer-head"><span>{}</span><span>{}</span></p>'
            '<p class="layer-sum">{}</p>{}</li>'.format(
                esc(layer.get("platform")),
                esc(layer.get("date")),
                esc(layer.get("summary")),
                layer_link,
            )
        )
    layer_html = '<ul class="layer-list">{}</ul>'.format("".join(layer_items)) if layer_items else ""

    short_evi = []
    for post in posts[:2]:
        meta_bits = [
            post.get("author"),
            post.get("date"),
            "赞 " + int_text(post.get("likes")),
        ]
        short_evi.append(
            '<li class="evi-item"><p class="evi-title">{}</p>'
            '<p class="evi-meta">{}</p></li>'.format(
                esc(post.get("title")),
                "".join("<span>{}</span>".format(esc(bit)) for bit in meta_bits if bit),
            )
        )

    full_evi = []
    for post in posts:
        metrics = "赞 {} · 藏 {} · 评 {}".format(
            int_text(post.get("likes")),
            int_text(post.get("collects")),
            int_text(post.get("comments")),
        )
        link = ""
        if post.get("url"):
            link = (
                '<a class="evi-link" href="{}" target="_blank" rel="noopener noreferrer">'
                "查看原帖 ↗</a>"
            ).format(esc(post.get("url")))
        flag = '<span class="flag">含商业推广</span>' if post.get("commercial") else ""
        full_evi.append(
            '<li class="evi-full-item"><p class="evi-full-title">{title}</p>'
            '<p class="evi-full-sum">{summary}</p>'
            '<p class="evi-full-meta"><span>{author}</span><span>{date}</span>'
            '<span>{metrics}</span>{flag}</p>{link}</li>'.format(
                title=esc(post.get("title")),
                summary=esc(post.get("summary")),
                author=esc(post.get("author")),
                date=esc(post.get("date")),
                metrics=esc(metrics),
                flag=flag,
                link=link,
            )
        )

    if evidence_pending:
        if evidence_status == "平台口碑":
            pending_note = "小红书证据待补，以下为平台公开口碑（携程/去哪儿）"
        elif evidence_status == "平台口碑不足":
            pending_note = "平台口碑不足，当前依据官方公开信息"
        elif evidence_status == "搜索引擎收录":
            pending_note = "小红书证据待补，以下为搜索引擎收录结果（非站内口碑）"
        else:
            pending_note = "小红书证据待补，当前依据：官方/平台口径"
        evidence_block = (
            '<p class="pending-note">{}</p>'.format(esc(pending_note))
            + platform_html
            + search_html
            + layer_html
            + '<p class="detail-concl"><b>结论</b>{}</p>'.format(esc(conclusion_text))
        )
    else:
        evidence_block = (
            '<h3>小红书证据<span class="h3-sub">共 {} 条</span></h3>'
            '<ol class="evi-full">{}</ol>'
            '<p class="detail-concl"><b>结论</b>{}</p>'
        ).format(len(posts), "".join(full_evi) or "<li>暂无</li>", esc(conclusion_text))

    dim_notes = [
        ("知名度", "{} / 5".format(fame), (dims.get("fame") or {}).get("note")),
        ("可玩性", "{} / 5".format(fun), (dims.get("fun") or {}).get("note")),
        ("建议时长", hours_text(hours), (dims.get("duration") or {}).get("note")),
        (
            "门票",
            ticket_text(raw_ticket),
            (dims.get("cost") or {}).get("note"),
        ),
        ("人流", level, (crowd.get("note") or "")),
        ("最佳时段", crowd.get("best_time"), ""),
        ("预约", (dims.get("cost") or {}).get("booking"), ""),
    ]
    dim_notes_html = "".join(
        "<div class=\"dim-note\"><dt>{}{}</dt>{}</div>".format(
            esc(label),
            '<span class="dim-note-v">{}</span>'.format(esc(value)) if value else "",
            "<dd>{}</dd>".format(esc(note)) if note else "",
        )
        for label, value, note in dim_notes
    )

    return """
<article class="spot" data-id="{sid}" data-city="{city}" data-themes="{themes}"
  data-fame="{fame}" data-fun="{fun}" data-crowd="{crowd_rank}"{cost_attr}
  data-hours="{hours}" aria-labelledby="name-{sid}">
  <div class="media">
    <img src="{img}" alt="{name}" loading="lazy" decoding="async">
    <span class="media-shade" aria-hidden="true"></span>
    <span class="media-place">{city}{district}</span>
    <span class="picked-badge" aria-hidden="true">已选</span>
  </div>
  <label class="pick">
    <input class="pick-input" type="checkbox" value="{sid}"{cost_attr}>
    <span class="pick-box" aria-hidden="true"></span>
    <span class="visually-hidden">选中 {name}</span>
  </label>
  <div class="body">
    <div class="tags">{tags}</div>
    <h2 class="name" id="name-{sid}">{name}</h2>
    <p class="sum">{summary}</p>
    <dl class="dims">
      <div class="dim"><dt>知名度</dt><dd>{fame_stars}</dd></div>
      <div class="dim"><dt>可玩性</dt><dd>{fun_stars}</dd></div>
      <div class="dim"><dt>建议时长</dt><dd>{hours_label}</dd></div>
      <div class="dim"><dt>门票</dt><dd class="{ticket_class}">{ticket_label}</dd></div>
      <div class="dim dim-wide"><dt>人流</dt>
        <dd><span class="lv lv-{crowd_cls}">{level}</span>
        <span class="dim-time">最佳 {best_time}</span></dd></div>
    </dl>
    <div class="verdict">
      <p class="verdict-head">{verdict_label}{conf_html}{pending_badge}</p>
      <p class="conclusion">{conclusion}</p>
      <ul class="evi">{short_evi}</ul>
    </div>
    <button class="more" type="button" aria-expanded="false" aria-controls="detail-{sid}">
      <span>完整证据与冬季提示</span><span class="more-arrow" aria-hidden="true">▾</span>
    </button>
  </div>
  <div class="detail" id="detail-{sid}" hidden>
    <div class="detail-cols">
      <section class="block">
        {evidence_block}
      </section>
      <section class="block">
        <h3>冬季提示</h3><p>{winter_note}</p>
        <h3>实战提示</h3><p>{tips}</p>
        <h3>为什么值得去</h3><p>{why}</p>
        <dl class="dim-notes">{dim_notes_html}</dl>
        <p class="fit"><span>适合</span>{good_for}</p>
        <p class="fit"><span>不适合</span>{bad_for}</p>
        <h3>位置</h3><p>{district} · {address}</p>
        <p class="credit">{img_credit}{img_captured}</p>
      </section>
    </div>
  </div>
</article>""".format(
        sid=sid,
        city=esc(spot.get("city")),
        district=" · " + esc(spot.get("district")) if spot.get("district") else "",
        themes=esc("|".join(spot.get("tags") or [])),
        fame=fame,
        fun=fun,
        crowd_rank=crowd_rank,
        cost_attr=cost_attr,
        hours=hours,
        name=esc(spot.get("name")),
        img=image_uri(image_base, image.get("file") or "", quality),
        tags="".join(tags),
        summary=esc(spot.get("summary")),
        fame_stars=stars(fame),
        fun_stars=stars(fun),
        hours_label=esc(hours_text(hours)),
        ticket_label=esc(ticket_text(raw_ticket)),
        ticket_class="" if ticket_known_flag else "dim-pending",
        crowd_cls=crowd_cls,
        level=esc(level),
        best_time=esc(crowd.get("best_time") or "—"),
        verdict_label=esc(verdict_label),
        conf_html=conf_html,
        conclusion=esc(conclusion_text),
        short_evi="".join(short_evi)
        or (
            '<li class="evi-empty">评论原文见下方展开区</li>'
            if evidence_status == "平台口碑"
            else '<li class="evi-empty">小红书证据待补，当前依据官方 / 平台信息</li>'
            if evidence_pending
            else '<li class="evi-empty">暂无口碑证据</li>'
        ),
        pending_badge=verdict_badge,
        evidence_block=evidence_block,
        winter_note=esc(spot.get("winter_note")),
        tips=esc(spot.get("tips")),
        why=esc(spot.get("why")),
        dim_notes_html=dim_notes_html,
        good_for=esc(spot.get("good_for")),
        bad_for=esc(spot.get("bad_for")),
        address=esc(spot.get("address")),
        img_credit=img_credit,
        img_captured=" · " + esc(image.get("captured")) if image.get("captured") else "",
    )


def render_filters(cities, count):
    chip = '<button type="button" class="chip{on}" data-value="{value}" aria-pressed="{pressed}">{label}</button>'
    city_chips = [chip.format(on=" on", pressed="true", value="全部", label="全部")]
    city_chips += [
        chip.format(on="", pressed="false", value=esc(city), label=esc(city)) for city in cities
    ]
    theme_chips = [chip.format(on=" on", pressed="true", value="全部", label="全部")]
    theme_chips += [
        chip.format(on="", pressed="false", value=esc(theme), label=esc(theme)) for theme in THEMES
    ]
    return (
        '<div class="chips" data-group="city" role="group" aria-label="按城市筛选">'
        + "".join(city_chips)
        + "</div>"
        '<div class="chips" data-group="theme" role="group" aria-label="按主题筛选">'
        + "".join(theme_chips)
        + "</div>"
        '<div class="sortbox"><label for="sort">排序</label>'
        '<select id="sort">'
        '<option value="fame">知名度优先</option>'
        '<option value="fun">可玩性优先</option>'
        '<option value="crowd">人流从低到高</option>'
        '<option value="cost">费用从低到高</option>'
        "</select>"
        '<div class="bulk"><button type="button" class="linkbtn" id="selectAll">全选</button>'
        '<button type="button" class="linkbtn" id="clearAll">清空</button></div>'
        '<span class="count" id="resultCount" aria-live="polite">显示 {} / {} 个</span></div>'.format(
            count, count
        )
    )


def render_off_section(spots, image_base, quality):
    if not spots:
        return ""
    groups = [
        ("closed", "冬季关闭", "本季闭园或停运，无法进入行程"),
        ("not_applicable", "不适用（不滑雪）", "客户已确认不滑雪，滑雪场与雪道不进入可选项"),
    ]
    blocks = []
    for status, title, hint in groups:
        items = [s for s in spots if str(s.get("status")) == status]
        if not items:
            continue
        cards = []
        for spot in items:
            source = spot.get("status_source") or ""
            pending = str(spot.get("evidence_status") or "") not in ("", "ok")
            media = ""
            if (spot.get("image") or {}).get("file"):
                media = (
                    '<div class="off-media"><img src="{}" alt="{}" loading="lazy" decoding="async"></div>'
                ).format(image_uri(image_base, spot["image"]["file"], quality), esc(spot.get("name")))
            if source and spot.get("status_source_url"):
                source_html = (
                    '<a class="off-link" href="{}" target="_blank" rel="noopener noreferrer">{}</a>'
                ).format(esc(spot.get("status_source_url")), esc(source))
            elif source:
                source_html = esc(source)
            else:
                source_html = "来源待补"
            cards.append(
                '<article class="off-card" data-id="{sid}" data-status="{status}">'
                '{media}<div class="off-top"><span class="off-badge">{label}</span>'
                '<span class="off-cat">{category}</span>'
                '{pending}</div>'
                '<h3 class="off-name">{name}</h3>'
                '<p class="off-place">{city}{district}</p>'
                '<p class="off-reason">{reason}</p>'
                '<p class="off-source">来源：{source}</p>'
                "</article>".format(
                    sid=esc(spot.get("id")),
                    status=esc(status),
                    label=esc(title),
                    category=esc(spot.get("category")),
                    pending='<span class="off-pending">口碑待补</span>' if pending else "",
                    media=media,
                    name=esc(spot.get("name")),
                    city=esc(spot.get("city")),
                    district=" · " + esc(spot.get("district")) if spot.get("district") else "",
                    reason=esc(spot.get("status_reason") or spot.get("status_note")),
                    source=source_html,
                )
            )
        blocks.append(
            '<div class="off-group">'
            '<h3 class="off-group-t">{title}<span>{n}</span></h3>'
            '<p class="off-group-hint">{hint}</p>'
            '<div class="off-grid">{cards}</div></div>'.format(
                title=esc(title), n=len(items), hint=esc(hint), cards="\n".join(cards)
            )
        )
    return """
<section class="off-section" aria-labelledby="offTitle">
  <div class="stage-head"><span id="offTitle">冬季关闭 / 不适用</span>
    <span class="stage-rule" aria-hidden="true"></span>
    <span class="off-count">{} 个 · 不可勾选</span></div>
  <p class="off-note">以下景点本季关闭或与本次行程不匹配，灰阶展示，不参与筛选与门票合计。</p>
{}
</section>""".format(len(spots), "\n".join(blocks))


def build_page(data, image_base, quality):
    meta = data.get("meta") or {}
    all_spots = data.get("spots") or []
    open_spots = [s for s in all_spots if str(s.get("status") or "open") == "open"]
    off_spots = [s for s in all_spots if str(s.get("status") or "open") != "open"]
    start, end = meta.get("startdate"), meta.get("backdate")
    span = day_span(start, end)
    people = int(num(meta.get("people"), 1)) or 1
    area = str(meta.get("area") or "东北")
    route = str(meta.get("route") or "长春进哈尔滨出")
    ski_text = "滑雪" if meta.get("ski") else "不滑雪"

    date_range = "{}{}".format(
        fmt_dot(start),
        "–" + fmt_dot(end)[5:]
        if fmt_dot(start)[:4] == fmt_dot(end)[:4] and len(fmt_dot(end)) == 10
        else ("–" + fmt_dot(end) if end else ""),
    )
    heading = " · ".join(part for part in (area, span) if part)
    constraint_parts = [span, "{} 人".format(people), date_range, route, ski_text]
    constraints_html = " · ".join(
        '<span class="dc">{}</span>'.format(esc(part)) for part in constraint_parts if part
    )

    cards = "\n".join(render_card(spot, image_base, quality) for spot in open_spots)
    off_html = render_off_section(off_spots, image_base, quality)
    built = date.today().isoformat()
    foot_stats = "{} · 共 {} 个可勾选景点".format(esc(area), len(open_spots))
    if off_spots:
        closed_n = sum(1 for s in off_spots if str(s.get("status")) == "closed")
        na_n = len(off_spots) - closed_n
        parts = []
        if closed_n:
            parts.append("{} 个冬季关闭".format(closed_n))
        if na_n:
            parts.append("{} 个不适用".format(na_n))
        foot_stats += " · " + " · ".join(parts)

    app = {
        "people": people,
        "area": area,
        "built": built,
    }
    app_json = json.dumps(app, ensure_ascii=False).replace("</", "<\\/")

    page = PAGE_TOP + CSS + PAGE_HTML + PAGE_JS
    replacements = {
        "@@TITLE@@": esc(heading + "｜景点勾选"),
        "@@HEADING@@": esc(heading),
        "@@CONSTRAINTS@@": constraints_html,
        "@@AREA@@": esc(area),
        "@@FILTERS@@": render_filters(data.get("cities") or [], len(open_spots)),
        "@@CARDS@@": cards,
        "@@OFF_SECTION@@": off_html,
        "@@COUNT@@": str(len(open_spots)),
        "@@FOOT_STATS@@": foot_stats,
        "@@APP_JSON@@": app_json,
        "@@BUILT@@": built,
    }
    for token, value in replacements.items():
        page = page.replace(token, value)
    if "@@" in page:
        leftover = page[page.index("@@") : page.index("@@") + 24]
        raise SystemExit("模板里还有未替换的占位符：" + leftover)
    return page


def main(argv=None):
    parser = argparse.ArgumentParser(description="构建单文件景点勾选页")
    parser.add_argument("--data", help="spots.json 路径")
    parser.add_argument("--images", help="图片根目录，默认取 JSON 所在目录")
    parser.add_argument("--out", help="输出 HTML 路径")
    parser.add_argument("--check", action="store_true", help="只校验数据，不生成页面")
    args = parser.parse_args(argv)

    data_path = Path(args.data).resolve() if args.data else DEFAULT_DATA
    if not data_path.is_file():
        print("找不到数据文件：" + str(data_path), file=sys.stderr)
        return 1
    image_base = Path(args.images).resolve() if args.images else data_path.parent
    out_path = Path(args.out).resolve() if args.out else DEFAULT_OUT

    try:
        data = json.loads(data_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print("spots.json 解析失败：{}（第 {} 行）".format(exc.msg, exc.lineno), file=sys.stderr)
        return 1

    errors, warnings = validate(data, image_base)
    for warning in warnings:
        print("  ! " + warning, file=sys.stderr)
    if errors:
        print("数据校验失败，共 {} 处：".format(len(errors)), file=sys.stderr)
        for error in errors:
            print("  - " + error, file=sys.stderr)
        return 1
    if data["meta"].get("sample"):
        print("数据里仍有 sample 标记，正式页不允许构建，请先确认 meta", file=sys.stderr)
        return 1
    if args.check:
        print("校验通过：{} 个景点".format(len(data["spots"])))
        return 0

    page, quality = "", QUALITY_STEPS[0]
    size = 0
    for quality in QUALITY_STEPS:
        page = build_page(data, image_base, quality)
        size = len(page.encode("utf-8"))
        if size <= MAX_PAGE_BYTES:
            break

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")

    spots = data["spots"]
    open_spots = [s for s in spots if str(s.get("status") or "open") == "open"]
    priced = sum(
        1 for spot in open_spots if ticket_known((spot["dimensions"].get("cost") or {}).get("ticket"))
    )
    print("已生成 " + str(out_path))
    print(
        "  {} 个可勾选 · {} 个关闭/不适用 · WebP q{} · {:.2f} MB · {} 可核价 / {} 待核实 · {}".format(
            len(open_spots),
            len(spots) - len(open_spots),
            quality,
            size / 1024 / 1024,
            priced,
            len(open_spots) - priced,
            data_path.name,
        )
    )
    if size > MAX_PAGE_BYTES:
        print("  ! 已降到最低质量 {}，单页仍超过 6 MB".format(quality), file=sys.stderr)
    return 0


# ---------------------------------------------------------------- 页面模板

PAGE_TOP = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#081726">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%23081726'/%3E%3Ccircle cx='16' cy='16' r='7' fill='%238fd8ff'/%3E%3C/svg%3E">
<title>@@TITLE@@</title>
<style>
"""

CSS = r"""
  :root{
    --ink:#081726; --ink-2:#0b1e2e; --paper:#eef5fa;
    --muted:#8ea9bd; --line:rgba(150,196,226,.16); --line-strong:rgba(150,196,226,.34);
    --ice:#8fd8ff; --ice-2:#4fb3e8; --amber:#ffce8f; --good:#8fe3b4; --warn:#ffa88f;
    --serif:"Songti SC","Noto Serif CJK SC","Source Han Serif SC",STSong,Songti,Georgia,serif;
    --sans:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans CJK SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  }
  *{box-sizing:border-box}
  html{-webkit-text-size-adjust:100%}
  body{
    margin:0; padding-bottom:124px; color:var(--paper);
    background:
      radial-gradient(1100px 560px at 10% -6%, rgba(79,179,232,.18), transparent 62%),
      radial-gradient(820px 460px at 94% 2%, rgba(143,216,255,.10), transparent 58%),
      var(--ink);
    font-family:var(--sans); font-size:15px; line-height:1.7;
    -webkit-font-smoothing:antialiased;
  }
  ::selection{background:rgba(143,216,255,.28)}
  img{max-width:100%}
  .visually-hidden{position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; border:0}

  .masthead{max-width:1180px; margin:0 auto; padding:52px 20px 26px}
  .kicker{margin:0 0 18px; font-size:11px; letter-spacing:.34em; color:var(--ice)}
  h1{
    margin:0 0 22px; font-family:var(--serif); font-weight:700;
    font-size:clamp(42px,9.2vw,80px); line-height:1.02; letter-spacing:.01em;
  }
  .dateline{margin:0 0 14px; font-size:13px; letter-spacing:.08em; color:#c3d7e6}
  .dateline .dc{white-space:nowrap}
  .lede{
    margin:0 0 10px; max-width:32em; font-family:var(--serif);
    font-size:clamp(16px,2.4vw,19px); line-height:1.7; color:#dce9f3;
  }
  .hint-line{margin:0; font-size:11.5px; letter-spacing:.06em; color:var(--muted)}

  .panel{
    position:sticky; top:0; z-index:30;
    background:rgba(8,23,38,.92);
    -webkit-backdrop-filter:blur(14px); backdrop-filter:blur(14px);
    border-top:1px solid var(--line); border-bottom:1px solid var(--line);
  }
  .panel-inner{max-width:1180px; margin:0 auto; padding:12px 20px 13px; display:flex; flex-direction:column; gap:9px}
  .chips{display:flex; gap:8px; overflow-x:auto; padding-bottom:2px; scrollbar-width:none}
  .chips::-webkit-scrollbar{display:none}
  .chip{
    flex:0 0 auto; font:inherit; font-size:12.5px; color:#c8dceb; white-space:nowrap;
    background:transparent; border:1px solid var(--line-strong); border-radius:999px;
    padding:5px 13px; cursor:pointer; transition:background .18s,border-color .18s,color .18s;
  }
  .chip:hover{border-color:var(--ice); color:#eaf6ff}
  .chip.on{background:var(--ice); border-color:var(--ice); color:#04131f; font-weight:600}
  .chip:focus-visible{outline:2px solid var(--ice); outline-offset:2px}
  .sortbox{display:flex; align-items:center; gap:10px; font-size:12px; color:var(--muted)}
  .sortbox label{font-size:10.5px; letter-spacing:.14em}
  .sortbox select{
    appearance:none; -webkit-appearance:none; font:inherit; font-size:12.5px;
    color:#dcebf6; background:rgba(143,216,255,.07); border:1px solid var(--line-strong);
    border-radius:6px; padding:4px 28px 4px 10px; cursor:pointer;
    background-image:linear-gradient(45deg,transparent 50%,#8fd8ff 50%),linear-gradient(135deg,#8fd8ff 50%,transparent 50%);
    background-position:calc(100% - 14px) 52%,calc(100% - 9px) 52%;
    background-size:5px 5px,5px 5px; background-repeat:no-repeat;
  }
  .sortbox select:focus-visible{outline:2px solid var(--ice); outline-offset:2px}
  .bulk{display:flex; align-items:center; gap:2px; margin-left:2px}
  .linkbtn{
    padding:2px 6px; font:inherit; font-size:11px; letter-spacing:.04em;
    color:var(--muted); background:none; border:0; border-bottom:1px solid rgba(150,196,226,.28);
    cursor:pointer;
  }
  .linkbtn:hover{color:var(--ice); border-bottom-color:var(--ice)}
  .linkbtn:focus-visible{outline:2px solid var(--ice); outline-offset:2px}
  .count{margin-left:auto; font-size:11.5px; letter-spacing:.04em; color:var(--muted); font-variant-numeric:tabular-nums}

  .stage{max-width:1180px; margin:0 auto; padding:26px 20px 0}
  .stage-head{display:flex; align-items:center; gap:14px; margin:0 0 18px; font-size:11px; letter-spacing:.24em; color:var(--muted)}
  .stage-rule{flex:1; height:1px; background:var(--line)}
  .noscript{margin:0 0 16px; padding:10px 14px; border:1px dashed var(--line-strong); font-size:12px; color:var(--amber)}
  .grid{display:grid; grid-template-columns:minmax(0,1fr); gap:26px}
  @media (min-width:820px){.grid{grid-template-columns:repeat(2,minmax(0,1fr)); gap:28px}}

  .spot{
    position:relative; display:flex; flex-direction:column; overflow:hidden; cursor:pointer;
    background:linear-gradient(168deg,#0f283c 0%,#0a1c2b 58%,#091826 100%);
    border:1px solid var(--line); border-radius:4px;
    transition:transform .25s ease,border-color .25s ease,box-shadow .25s ease;
  }
  .spot[hidden]{display:none}
  .spot:hover{transform:translateY(-3px); border-color:var(--line-strong); box-shadow:0 22px 46px rgba(0,0,0,.35)}
  .spot.is-picked{border-color:var(--ice); box-shadow:0 0 0 1px var(--ice),0 24px 50px rgba(79,179,232,.22)}
  .spot.is-picked::after{content:""; position:absolute; inset:0; border-radius:4px; box-shadow:inset 0 0 0 1px rgba(143,216,255,.5); pointer-events:none}

  .media{position:relative; aspect-ratio:16/10; overflow:hidden; background:#0a1a29}
  .media img{display:block; width:100%; height:100%; object-fit:cover; transform:scale(1.01); transition:transform .7s ease}
  .spot:hover .media img{transform:scale(1.045)}
  .media-shade{position:absolute; inset:0; background:linear-gradient(180deg,rgba(5,15,25,0) 42%,rgba(5,15,25,.72) 100%)}
  .media-place{
    position:absolute; left:14px; bottom:12px; padding:2px 9px; border-radius:2px;
    font-size:11px; letter-spacing:.12em; color:#eaf6ff;
    background:rgba(6,20,32,.5); border:1px solid rgba(190,226,247,.28);
  }
  .picked-badge{
    position:absolute; left:0; top:0; padding:4px 10px 5px;
    font-size:10.5px; font-weight:700; letter-spacing:.2em;
    color:#04131f; background:var(--ice);
    opacity:0; transform:translateY(-100%); transition:opacity .22s,transform .22s;
  }
  .spot.is-picked .picked-badge{opacity:1; transform:none}

  .pick{position:absolute; top:12px; right:12px; z-index:3; width:36px; height:36px; display:grid; place-items:center; cursor:pointer}
  .pick-input{position:absolute; inset:0; width:100%; height:100%; margin:0; opacity:0; cursor:pointer}
  .pick-box{
    display:grid; place-items:center; width:26px; height:26px; border-radius:50%;
    border:1.5px solid rgba(233,246,255,.75); background:rgba(6,20,32,.42);
    -webkit-backdrop-filter:blur(4px); backdrop-filter:blur(4px); transition:.18s;
  }
  .pick-box::after{content:"✓"; font-size:15px; line-height:1; color:#04131f; opacity:0; transform:scale(.4); transition:.16s}
  .pick-input:checked + .pick-box{background:var(--ice); border-color:var(--ice)}
  .pick-input:checked + .pick-box::after{opacity:1; transform:none}
  .pick-input:focus-visible + .pick-box{outline:2px solid var(--ice); outline-offset:3px}

  .body{display:flex; flex-direction:column; flex:1; padding:18px 18px 0}
  .tags{display:flex; flex-wrap:wrap; gap:6px; margin-bottom:10px}
  .tag{font-size:10.5px; letter-spacing:.1em; color:#a9cbe0; border:1px solid rgba(143,216,255,.24); border-radius:2px; padding:1px 7px}
  .tag-cat{color:#04131f; background:rgba(143,216,255,.8); border-color:transparent; font-weight:600}
  .tag-pending{color:#2a1708; background:#ffb16b; border-color:transparent; font-weight:600; letter-spacing:.06em}
  .tag-search{color:#dce8f1; background:rgba(160,190,210,.16); border-color:rgba(160,190,210,.42); font-weight:600; letter-spacing:.06em}
  .tag-platform{color:#d9efe8; background:rgba(120,200,170,.14); border-color:rgba(120,200,170,.42); font-weight:600; letter-spacing:.06em}
  .name{margin:0 0 8px; font-family:var(--serif); font-weight:700; font-size:clamp(21px,4.6vw,25px); line-height:1.25; letter-spacing:.01em; color:#f2f8fc}
  .sum{margin:0; font-size:13.5px; line-height:1.75; color:#b7cddd}

  .dims{display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:11px 10px; margin:16px 0 0; padding:13px 0 0; border-top:1px solid var(--line)}
  .dim{min-width:0}
  .dim dt{margin-bottom:3px; font-size:9.5px; letter-spacing:.16em; color:var(--muted)}
  .dim dd{margin:0; font-size:12.5px; line-height:1.45; color:#e4f1fa; font-variant-numeric:tabular-nums}
  .dim-wide{grid-column:1/-1; display:flex; align-items:baseline; gap:8px}
  .dim-wide dt{margin:0}
  .dim-wide dd{display:flex; flex-wrap:wrap; align-items:baseline; gap:8px}
  .dim-time{font-size:11px; color:var(--muted)}
  .stars{font-size:11.5px; letter-spacing:1px; white-space:nowrap}
  .stars b{font-weight:400; color:var(--ice)}
  .stars i{font-style:normal; color:rgba(143,216,255,.24)}
  .dim-pending{font-size:11px; color:var(--amber)}
  .lv{font-size:11.5px; padding:0 6px; border-radius:2px}
  .lv-high{color:#ffb2a0; background:rgba(255,159,138,.16)}
  .lv-mid{color:var(--amber); background:rgba(255,206,143,.14)}
  .lv-low{color:var(--good); background:rgba(143,227,180,.14)}

  .verdict{margin-top:16px; padding:12px 13px; background:rgba(143,216,255,.05); border-left:2px solid var(--ice-2)}
  .verdict-head{display:flex; align-items:center; gap:8px; margin:0 0 6px; font-size:9.5px; letter-spacing:.2em; color:var(--muted)}
  .conf{padding:0 5px; font-size:9.5px; letter-spacing:.06em; color:var(--ice); border:1px solid rgba(143,216,255,.3); border-radius:2px}
  .badge-pending{padding:1px 6px; font-size:9px; letter-spacing:.08em; color:#2a1708; background:#ffb16b; border-radius:2px; font-weight:600}
  .badge-search{padding:1px 6px; font-size:9px; letter-spacing:.08em; color:#dce8f1; background:rgba(160,190,210,.2); border:1px solid rgba(160,190,210,.45); border-radius:2px; font-weight:600}
  .badge-platform{padding:1px 6px; font-size:9px; letter-spacing:.08em; color:#d9efe8; background:rgba(120,200,170,.16); border:1px solid rgba(120,200,170,.45); border-radius:2px; font-weight:600}
  .conf-mid{color:var(--amber); border-color:rgba(255,206,143,.32)}
  .conf-low{color:var(--warn); border-color:rgba(255,159,138,.36)}
  .conclusion{margin:0; font-size:13px; line-height:1.65; color:#e2eff8}
  .evi{list-style:none; margin:10px 0 0; padding:0}
  .evi-item{display:flex; flex-direction:column; gap:3px; padding-top:7px; border-top:1px solid var(--line)}
  .evi-item + .evi-item{margin-top:7px}
  .evi-title{margin:0; font-size:12px; color:#cfe3f1; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden}
  .evi-meta{display:flex; gap:10px; margin:0; font-size:10.5px; color:var(--muted); font-variant-numeric:tabular-nums}
  .evi-empty{font-size:12px; color:var(--muted)}

  .more{
    display:flex; align-items:center; justify-content:space-between; gap:10px; width:100%;
    margin-top:auto; padding:14px 0 13px; background:none; border:0; border-top:1px dashed var(--line);
    font:inherit; font-size:11.5px; letter-spacing:.08em; color:var(--ice); text-align:left; cursor:pointer;
  }
  .more:hover{color:#d7f1ff}
  .more:focus-visible{outline:2px solid var(--ice); outline-offset:2px}
  .more-arrow{transition:transform .2s}
  .more[aria-expanded="true"] .more-arrow{transform:rotate(180deg)}

  .detail{padding:16px 18px 20px; border-top:1px solid var(--line); background:rgba(3,12,20,.4); cursor:auto}
  .detail[hidden]{display:none}
  .detail-cols{display:grid; gap:20px}
  @media (min-width:560px){.detail-cols{grid-template-columns:1fr 1fr}}
  .block h3{display:flex; align-items:baseline; gap:8px; margin:16px 0 6px; font-size:9.5px; font-weight:600; letter-spacing:.2em; color:var(--muted)}
  .block h3:first-child{margin-top:0}
  .h3-sub{font-size:9.5px; letter-spacing:.04em; color:rgba(143,216,255,.65)}
  .block p{margin:0 0 8px; font-size:12.3px; line-height:1.72; color:#b3c9da}
  .evi-full{list-style:none; margin:0; padding:0}
  .evi-full-item{padding:10px 0; border-top:1px solid var(--line)}
  .evi-full-title{margin:0 0 4px; font-size:12.8px; line-height:1.5; color:#e2eff8}
  .evi-full-sum{margin:0 0 6px; font-size:11.8px; line-height:1.65; color:#a9c0d2}
  .evi-full-meta{display:flex; flex-wrap:wrap; gap:4px 10px; margin:0 0 5px; font-size:10.5px; color:var(--muted); font-variant-numeric:tabular-nums}
  .flag{padding:0 5px; font-size:9.5px; color:var(--amber); border:1px solid rgba(255,206,143,.3); border-radius:2px}
  .evi-link{font-size:11px; color:var(--ice); text-decoration:none; border-bottom:1px solid rgba(143,216,255,.35)}
  .evi-link:hover{color:#fff}
  .detail-concl{margin-top:10px !important; color:#dbeaf6 !important}
  .detail-concl b{margin-right:6px; font-size:10px; font-weight:600; letter-spacing:.1em; color:var(--ice)}
  .pending-note{margin:0 0 10px; padding:9px 11px; font-size:11.5px; line-height:1.7; color:#f0d3b4; background:rgba(255,177,107,.08); border-left:2px solid #ffb16b}
  .layer-list{list-style:none; margin:0 0 4px; padding:0}
  .layer-item{padding:8px 0; border-top:1px solid var(--line)}
  .layer-head{display:flex; flex-wrap:wrap; gap:4px 10px; margin:0 0 3px; font-size:10px; letter-spacing:.06em; color:var(--muted)}
  .layer-sum{margin:0 0 4px; font-size:11.8px; line-height:1.65; color:#a9c0d2}
  .search-block{margin:0 0 14px; padding:11px 12px; background:rgba(160,190,210,.05); border-left:2px solid rgba(160,190,210,.5)}
  .search-block h3{margin:0 0 4px}
  .search-label{margin:0 0 2px; font-size:9.5px; letter-spacing:.08em; color:var(--muted)}
  .search-note{margin:0 0 8px; font-size:10.5px; color:#b4c8d8}
  .search-list{list-style:none; margin:0; padding:0}
  .search-item{padding:8px 0; border-top:1px solid var(--line)}
  .search-title{display:block; margin-bottom:3px; font-size:12.4px; line-height:1.5; color:#dcecf8; text-decoration:none}
  .search-title:hover{color:var(--ice); text-decoration:underline}
  .search-snippet{margin:0 0 3px; font-size:11.4px; line-height:1.65; color:#a2b8c8}
  .search-meta{margin:0; font-size:9.5px; letter-spacing:.06em; color:#7f97a9}
  .platform-block{margin:0 0 14px; padding:11px 12px; background:rgba(120,200,170,.05); border-left:2px solid rgba(120,200,170,.5)}
  .platform-block h3{margin:0 0 4px}
  .platform-note{margin:0 0 2px; font-size:10.5px; color:#b7d8cc}
  .platform-meta{margin:0 0 8px; font-size:9.5px; letter-spacing:.06em; color:var(--muted)}
  .src-block{padding-top:8px; border-top:1px solid var(--line)}
  .src-block + .src-block{margin-top:8px}
  .src-head{display:flex; flex-wrap:wrap; gap:4px 10px; margin:0 0 4px; font-size:10px; letter-spacing:.05em; color:var(--muted)}
  .src-name{color:#d9efe8; text-decoration:none}
  .src-name:hover{text-decoration:underline}
  .rv-list{list-style:none; margin:0; padding:0}
  .rv-item{padding:7px 0; border-top:1px dashed rgba(150,196,226,.14)}
  .rv-text{margin:0 0 4px; font-size:11.8px; line-height:1.7; color:#a9c0d2}
  .rv-meta{display:flex; flex-wrap:wrap; gap:4px 9px; margin:0; font-size:9.5px; letter-spacing:.04em; color:#7f97a9}
  .dim-notes{margin:0 0 10px; padding:0; display:grid; gap:6px}
  .dim-note{display:grid; grid-template-columns:96px 1fr; gap:8px; padding-top:5px; font-size:11.5px; border-top:1px solid rgba(150,196,226,.08)}
  .dim-note dt{font-size:11px; letter-spacing:.04em; color:var(--muted)}
  .dim-note-v{display:block; font-size:10.5px; color:rgba(143,216,255,.7)}
  .dim-note dd{margin:0; font-size:11.5px; line-height:1.6; color:#b3c9da}
  .fit{font-size:12.3px !important; color:#b3c9da !important}
  .fit span{margin-right:8px; font-size:10px; letter-spacing:.14em; color:var(--muted)}
  .credit{margin-top:10px !important; font-size:10.5px !important; color:var(--muted) !important}

  .empty{margin:10px 0 30px; padding:38px 20px; text-align:center; border:1px dashed var(--line-strong); border-radius:4px}
  .empty-t{margin:0 0 4px; font-family:var(--serif); font-size:19px; color:#e6f2fa}
  .empty-s{margin:0 0 14px; font-size:12.5px; color:var(--muted)}

  .off-section{margin-top:44px; padding-top:26px; border-top:1px solid var(--line)}
  .off-section .stage-head{margin-bottom:6px}
  .off-count{margin-left:auto; font-size:11px; letter-spacing:.04em; color:var(--muted)}
  .off-note{margin:0 0 16px; font-size:11.5px; color:var(--muted)}
  .off-group + .off-group{margin-top:26px}
  .off-group-t{margin:0 0 2px; font-family:var(--serif); font-weight:700; font-size:14px; color:#cfdde8}
  .off-group-t span{margin-left:7px; font-family:var(--sans); font-weight:400; font-size:10px; letter-spacing:.1em; color:var(--muted)}
  .off-group-hint{margin:0 0 12px; font-size:10.5px; color:#7f97a9}
  .off-grid{display:grid; grid-template-columns:1fr; gap:14px}
  @media (min-width:760px){.off-grid{grid-template-columns:1fr 1fr}}
  .off-card{
    padding:16px 18px 15px; border:1px dashed rgba(150,196,226,.24); border-radius:4px;
    background:rgba(255,255,255,.018); filter:grayscale(1); opacity:.8; cursor:default;
  }
  .off-media{aspect-ratio:16/10; margin:-4px 0 13px; overflow:hidden; border-radius:2px; background:#0d2133}
  .off-media img{display:block; width:100%; height:100%; object-fit:cover}
  .off-top{display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:8px}
  .off-badge{padding:2px 7px; font-size:10px; letter-spacing:.14em; color:#c3d2de; border:1px solid rgba(200,214,226,.4); border-radius:2px}
  .off-cat{font-size:10px; letter-spacing:.1em; color:var(--muted)}
  .off-pending{padding:1px 6px; font-size:9px; letter-spacing:.06em; color:#f3ddc4; background:rgba(255,177,107,.28); border-radius:2px}
  .off-name{margin:0 0 4px; font-family:var(--serif); font-weight:700; font-size:19px; color:#dbe5ee}
  .off-place{margin:0 0 8px; font-size:11px; letter-spacing:.06em; color:var(--muted)}
  .off-reason{margin:0 0 8px; font-size:12.5px; line-height:1.7; color:#aebfcd}
  .off-source{margin:0; font-size:10.5px; line-height:1.6; color:#7f97a9; word-break:break-word}
  .off-link{color:#9fb6c7; text-decoration:underline}

  .foot{max-width:1180px; margin:36px auto 0; padding:22px 20px 30px; border-top:1px solid var(--line); font-size:11px; line-height:1.9; letter-spacing:.05em; color:var(--muted)}
  .foot p{margin:0}

  .dock{position:fixed; left:0; right:0; bottom:0; z-index:50; background:rgba(6,18,30,.94); border-top:1px solid var(--line-strong); -webkit-backdrop-filter:blur(18px); backdrop-filter:blur(18px)}
  .dock-inner{display:flex; align-items:center; gap:12px; max-width:1180px; margin:0 auto; padding:11px 16px calc(11px + env(safe-area-inset-bottom))}
  .dock-text{flex:1; min-width:0}
  .dock-main{display:flex; flex-wrap:wrap; align-items:baseline; gap:6px; margin:0; font-size:13.5px; font-weight:600; color:#eaf4fb; font-variant-numeric:tabular-nums}
  .dock-main #pickSum{font-weight:400; color:#c2d6e5}
  .dot{font-weight:400; color:var(--muted)}
  .dock-hint{margin:1px 0 0; font-size:10.5px; line-height:1.55; letter-spacing:.04em; color:var(--muted)}
  .cta{
    flex:0 0 auto; padding:11px 20px; border:0; border-radius:999px; cursor:pointer;
    font:inherit; font-size:13.5px; font-weight:700; letter-spacing:.02em; color:#04131f;
    background:linear-gradient(135deg,#a8e4ff,#4fb3e8); box-shadow:0 10px 24px rgba(79,179,232,.28);
    transition:transform .2s,box-shadow .2s,background .2s,color .2s;
  }
  .cta:hover:not(:disabled){transform:translateY(-1px); box-shadow:0 14px 30px rgba(79,179,232,.4)}
  .cta:disabled{background:rgba(150,196,226,.16); color:rgba(233,246,255,.42); box-shadow:none; cursor:not-allowed}
  .cta:focus-visible{outline:2px solid var(--ice); outline-offset:3px}

  .sheet{
    width:min(560px,calc(100% - 28px)); max-height:min(84vh,760px); padding:0;
    color:var(--paper); background:#0b2131; border:0; border-radius:6px;
    box-shadow:0 40px 90px rgba(0,0,0,.6); overflow:hidden;
  }
  .sheet::backdrop{background:rgba(3,10,17,.72); -webkit-backdrop-filter:blur(4px); backdrop-filter:blur(4px)}
  .sheet-form{display:flex; flex-direction:column; max-height:inherit}
  .sheet-head{display:flex; align-items:flex-start; justify-content:space-between; gap:12px; padding:20px 22px 14px; border-bottom:1px solid var(--line)}
  .sheet-kicker{margin:0 0 4px; font-size:9.5px; letter-spacing:.26em; color:var(--ice)}
  .sheet-head h2{margin:0; font-family:var(--serif); font-size:22px; line-height:1.3}
  .sheet-sub{margin:4px 0 0; font-size:11.5px; color:var(--muted)}
  .sheet-x{width:32px; height:32px; border-radius:50%; font-size:17px; line-height:1; color:#cfe3f1; background:none; border:1px solid var(--line-strong); cursor:pointer}
  .sheet-x:hover{border-color:var(--ice); color:#fff}
  .sheet-body{padding:6px 22px 4px; overflow:auto}
  .sheet-list{list-style:none; margin:0; padding:0}
  .sheet-list li{display:flex; align-items:baseline; gap:12px; padding:11px 0; border-bottom:1px solid var(--line)}
  .sheet-name{flex:1; min-width:0; font-size:13.5px; color:#eaf4fb}
  .sheet-name small{display:block; margin-top:1px; font-size:10.5px; letter-spacing:.06em; color:var(--muted)}
  .sheet-meta{white-space:nowrap; font-size:11.5px; color:#b9cfe0; font-variant-numeric:tabular-nums}
  .copy-box{margin:14px 0 4px; border:1px solid var(--line); border-radius:4px; overflow:hidden}
  .copy-head{display:flex; justify-content:space-between; padding:7px 10px; font-size:9.5px; letter-spacing:.18em; color:var(--muted); background:rgba(143,216,255,.05)}
  .copy-box pre{
    margin:0; max-height:9.5em; overflow:auto; padding:10px;
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11px; line-height:1.75;
    color:#c9dceb; background:rgba(3,12,20,.5); white-space:pre-wrap; overflow-wrap:break-word; word-break:normal;
  }
  .sheet-note{margin:10px 0 14px; font-size:10.5px; color:var(--muted)}
  .sheet-actions{display:flex; gap:10px; padding:14px 22px calc(16px + env(safe-area-inset-bottom)); border-top:1px solid var(--line); background:rgba(6,20,32,.6)}
  .btn-copy{flex:1; padding:12px 16px; border:0; border-radius:4px; cursor:pointer; font:inherit; font-size:13.5px; font-weight:700; color:#04131f; background:linear-gradient(135deg,#a8e4ff,#4fb3e8)}
  .btn-copy:hover{filter:brightness(1.06)}
  .btn-ghost{padding:12px 18px; font:inherit; font-size:12.5px; color:#cfe3f1; background:none; border:1px solid var(--line-strong); border-radius:4px; cursor:pointer}
  .btn-ghost:hover{border-color:var(--ice); color:#fff}
  .btn-copy:focus-visible,.btn-ghost:focus-visible{outline:2px solid var(--ice); outline-offset:2px}
  @media (max-width:600px){
    .sheet{inset:auto 0 0 0; width:100%; max-width:none; max-height:88vh; margin:0; border-radius:14px 14px 0 0}
  }

  .toast{
    position:fixed; left:50%; bottom:88px; z-index:60; max-width:calc(100% - 32px);
    padding:9px 16px; border-radius:999px; font-size:12px; text-align:center;
    color:#071927; background:rgba(233,246,255,.96); box-shadow:0 14px 30px rgba(0,0,0,.35);
    opacity:0; transform:translate(-50%,12px); pointer-events:none; transition:opacity .25s,transform .25s;
  }
  .toast.show{opacity:1; transform:translate(-50%,0)}

  @media (max-width:430px){
    .masthead{padding:38px 18px 22px}
    .panel-inner{padding:10px 15px 11px}
    .stage{padding:22px 15px 0}
    .body{padding:16px 15px 0}
    .detail{padding:15px 15px 18px}
    .dock-main{font-size:12.5px}
    .cta{padding:11px 15px; font-size:12.5px}
  }
  @media (min-width:1024px){.masthead{padding-top:64px}}
  @media (prefers-reduced-motion:reduce){
    *,*::before,*::after{transition:none !important; animation:none !important}
    .spot:hover{transform:none}
  }
"""

PAGE_HTML = r"""</style>
</head>
<body>
<header class="masthead">
  <p class="kicker">NORTHEAST · 2027 春节</p>
  <h1>@@HEADING@@</h1>
  <p class="dateline">@@CONSTRAINTS@@</p>
  <p class="lede">勾选你想去的地方，提交后我们按选择排路线。</p>
  <p class="hint-line">整卡可点选 · 选择会写进网址，刷新不丢</p>
</header>

<section class="panel" aria-label="筛选与排序">
  <div class="panel-inner">
    @@FILTERS@@
  </div>
</section>

<main class="stage">
  <div class="stage-head">
    <span>候选清单</span><span class="stage-rule" aria-hidden="true"></span>
  </div>
  <noscript><p class="noscript">本页的勾选、筛选和生成清单需要 JavaScript；景点内容仍可正常阅读。</p></noscript>
  <div class="grid" id="list">
@@CARDS@@
  </div>
  <div class="empty" id="empty" hidden>
    <p class="empty-t">这个组合下没有景点</p>
    <p class="empty-s">换个城市或主题试试。</p>
    <button type="button" class="chip" id="resetFilters">清除筛选</button>
  </div>
@@OFF_SECTION@@
</main>

<footer class="foot">
  <p>@@FOOT_STATS@@ · 图片全部内嵌</p>
  <p>票价与开放信息以景区官方为准，未取到官方价目的标注「待核实」；图片来自小红书公开笔记实拍，来源见各卡详情。</p>
  <p>构建于 @@BUILT@@ · 单页离线可开</p>
</footer>

<div class="dock" role="region" aria-label="选择汇总">
  <div class="dock-inner">
    <div class="dock-text">
      <p class="dock-main" aria-live="polite"><span id="pickCount">已选 0 个</span><span class="dot">·</span><span id="pickSum">门票合计 ¥0</span></p>
      <p class="dock-hint" id="dockHint">先勾选至少 1 个景点</p>
    </div>
    <button type="button" class="cta" id="cta" disabled aria-describedby="dockHint">生成选择清单</button>
  </div>
</div>

<dialog class="sheet" id="sheet" aria-labelledby="sheetTitle">
  <form method="dialog" class="sheet-form">
    <div class="sheet-head">
      <div>
        <p class="sheet-kicker">选择清单</p>
        <h2 id="sheetTitle">共 <span id="sheetCount">0</span> 个景点</h2>
        <p class="sheet-sub" id="sheetSub"></p>
      </div>
      <button type="submit" class="sheet-x" aria-label="关闭清单">×</button>
    </div>
    <div class="sheet-body">
      <ul class="sheet-list" id="sheetList"></ul>
      <div class="copy-box">
        <div class="copy-head"><span>纯文本</span><span id="copyLines">0 行</span></div>
        <pre id="plainText" tabindex="0" aria-label="纯文本清单"></pre>
      </div>
      <p class="sheet-note">每行一个景点，末尾带 id，可直接粘贴给我们。</p>
    </div>
    <div class="sheet-actions">
      <button type="button" class="btn-copy" id="copyBtn">复制清单</button>
      <button type="submit" class="btn-ghost">关闭</button>
    </div>
  </form>
</dialog>
<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script id="app-config" type="application/json">@@APP_JSON@@</script>
<script>
"""

PAGE_JS = r"""(function () {
  'use strict';

  var cfg = {};
  try { cfg = JSON.parse(document.getElementById('app-config').textContent || '{}'); } catch (err) { cfg = {}; }
  var people = Math.max(1, parseInt(cfg.people, 10) || 1);

  var list = document.getElementById('list');
  if (!list) return;
  var cards = Array.prototype.slice.call(list.querySelectorAll('.spot'));
  var inputs = Array.prototype.slice.call(list.querySelectorAll('.pick-input'));
  var emptyBox = document.getElementById('empty');
  var resultCount = document.getElementById('resultCount');
  var pickCount = document.getElementById('pickCount');
  var pickSum = document.getElementById('pickSum');
  var dockHint = document.getElementById('dockHint');
  var cta = document.getElementById('cta');
  var toastEl = document.getElementById('toast');
  var sheet = document.getElementById('sheet');
  var sheetList = document.getElementById('sheetList');
  var sheetCount = document.getElementById('sheetCount');
  var sheetSub = document.getElementById('sheetSub');
  var plainText = document.getElementById('plainText');
  var copyLines = document.getElementById('copyLines');
  var copyBtn = document.getElementById('copyBtn');
  var sortSelect = document.getElementById('sort');

  var state = { city: '全部', theme: '全部', sort: 'fame' };
  var toastTimer = null;
  var lastLines = [];

  function formatMoney(value) {
    return '¥' + Number(value || 0).toLocaleString('zh-CN');
  }
  function readNumber(card, key) {
    return parseFloat(card.getAttribute('data-' + key)) || 0;
  }
  function toast(message) {
    toastEl.textContent = message;
    toastEl.classList.add('show');
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () { toastEl.classList.remove('show'); }, 2400);
  }
  function each(nodes, fn) {
    Array.prototype.forEach.call(nodes, fn);
  }

  /* ---------- 筛选 ---------- */
  function applyFilters() {
    var shown = 0;
    cards.forEach(function (card) {
      var cityOk = state.city === '全部' || card.getAttribute('data-city') === state.city;
      var themes = (card.getAttribute('data-themes') || '').split('|');
      var themeOk = state.theme === '全部' || themes.indexOf(state.theme) !== -1;
      var ok = cityOk && themeOk;
      card.hidden = !ok;
      if (ok) shown += 1;
    });
    emptyBox.hidden = shown !== 0;
    resultCount.textContent = '显示 ' + shown + ' / ' + cards.length + ' 个';
  }

  function resetChips() {
    state.city = '全部';
    state.theme = '全部';
    each(document.querySelectorAll('.chips'), function (group) {
      each(group.querySelectorAll('.chip'), function (chip) {
        var on = chip.getAttribute('data-value') === '全部';
        chip.classList.toggle('on', on);
        chip.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
    });
  }

  each(document.querySelectorAll('.chips'), function (group) {
    group.addEventListener('click', function (event) {
      var chip = event.target.closest('.chip');
      if (!chip || !group.contains(chip)) return;
      each(group.querySelectorAll('.chip'), function (item) {
        var on = item === chip;
        item.classList.toggle('on', on);
        item.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      state[group.getAttribute('data-group')] = chip.getAttribute('data-value');
      applyFilters();
    });
  });

  var resetBtn = document.getElementById('resetFilters');
  if (resetBtn) {
    resetBtn.addEventListener('click', function () {
      resetChips();
      applyFilters();
    });
  }

  /* ---------- 全选 / 清空 ---------- */
  function setPicked(card, on) {
    var input = card.querySelector('.pick-input');
    if (!input || input.checked === on) return 0;
    input.checked = on;
    card.classList.toggle('is-picked', on);
    return 1;
  }
  var selectAllBtn = document.getElementById('selectAll');
  if (selectAllBtn) {
    selectAllBtn.addEventListener('click', function () {
      var changed = 0;
      cards.forEach(function (card) {
        if (!card.hidden) changed += setPicked(card, true);
      });
      updateDock();
      toast(changed ? '已选中当前筛选的 ' + changed + ' 个景点' : '当前筛选下都已选中');
    });
  }
  var clearAllBtn = document.getElementById('clearAll');
  if (clearAllBtn) {
    clearAllBtn.addEventListener('click', function () {
      var changed = 0;
      cards.forEach(function (card) { changed += setPicked(card, false); });
      updateDock();
      toast(changed ? '已清空 ' + changed + ' 个选择' : '还没有选中任何景点');
    });
  }

  /* ---------- 排序 ---------- */
  var sorters = {
    fame: function (a, b) {
      return readNumber(b, 'fame') - readNumber(a, 'fame') || readNumber(b, 'fun') - readNumber(a, 'fun');
    },
    fun: function (a, b) {
      return readNumber(b, 'fun') - readNumber(a, 'fun') || readNumber(b, 'fame') - readNumber(a, 'fame');
    },
    crowd: function (a, b) {
      return readNumber(a, 'crowd') - readNumber(b, 'crowd') || readNumber(b, 'fame') - readNumber(a, 'fame');
    },
    cost: function (a, b) {
      var ca = cardCost(a);
      var cb = cardCost(b);
      if (ca === cb) return readNumber(b, 'fame') - readNumber(a, 'fame');
      return ca - cb;
    }
  };
  function applySort() {
    var sorted = cards.slice().sort(sorters[state.sort] || sorters.fame);
    var frag = document.createDocumentFragment();
    sorted.forEach(function (card) { frag.appendChild(card); });
    list.appendChild(frag);
  }
  if (sortSelect) {
    sortSelect.addEventListener('change', function () {
      state.sort = sortSelect.value;
      applySort();
    });
  }

  /* ---------- 勾选与底部汇总 ---------- */
  function selectedInputs() {
    return inputs.filter(function (input) { return input.checked; });
  }
  function ticketOf(input) {
    var raw = input.getAttribute('data-cost');
    if (raw === null || raw === '') return null;
    var value = parseFloat(raw);
    return isNaN(value) ? null : value;
  }
  function cardCost(card) {
    var raw = card.getAttribute('data-cost');
    if (raw === null || raw === '') return Infinity;
    var value = parseFloat(raw);
    return isNaN(value) ? Infinity : value;
  }
  function ticketSum(picks) {
    return picks.reduce(function (sum, input) {
      var price = ticketOf(input);
      return price === null ? sum : sum + price;
    }, 0);
  }
  function syncHash(picks) {
    var ids = picks.map(function (input) { return input.value; });
    var hash = ids.length ? '#picked=' + ids.join(',') : '';
    if (location.hash === hash) return;
    try {
      window.history.replaceState(null, '', location.pathname + location.search + hash);
    } catch (err) {
      if (hash) location.hash = hash.slice(1);
    }
  }
  function updateDock(options) {
    var picks = selectedInputs();
    var priced = picks.filter(function (input) { return ticketOf(input) !== null; });
    var pending = picks.length - priced.length;
    var perPerson = ticketSum(picks);
    pickCount.textContent = '已选 ' + picks.length + ' 个';
    pickSum.textContent = '门票合计 ' + formatMoney(perPerson * people);
    cta.disabled = picks.length === 0;
    if (!picks.length) {
      dockHint.textContent = '先勾选至少 1 个景点';
    } else {
      dockHint.textContent = '已含 ' + priced.length + ' 个可核价景点' +
        (pending ? '，' + pending + ' 个待核实' : '');
    }
    if (!options || !options.silent) syncHash(picks);
  }

  function applyIds(ids) {
    var known = [];
    inputs.forEach(function (input) {
      var on = ids.indexOf(input.value) !== -1;
      input.checked = on;
      var card = input.closest('.spot');
      if (card) card.classList.toggle('is-picked', on);
      if (on) known.push(input.value);
    });
    var missing = ids.filter(function (id) { return known.indexOf(id) === -1; }).length;
    if (missing) toast('有 ' + missing + ' 个已选景点不在本页，已忽略');
  }
  function readHashIds() {
    var match = /picked=([^&]*)/.exec(location.hash || '');
    if (!match) return [];
    var raw = match[1];
    try { raw = decodeURIComponent(raw); } catch (err) { raw = match[1]; }
    return raw.split(',').map(function (item) { return item.trim(); }).filter(Boolean);
  }

  list.addEventListener('change', function (event) {
    var input = event.target;
    if (!input.classList || !input.classList.contains('pick-input')) return;
    var card = input.closest('.spot');
    if (card) card.classList.toggle('is-picked', input.checked);
    updateDock();
  });

  list.addEventListener('click', function (event) {
    var more = event.target.closest('.more');
    if (more) {
      toggleDetail(more);
      return;
    }
    if (event.target.closest('a,button,label,input,.detail')) return;
    var card = event.target.closest('.spot');
    if (!card) return;
    var input = card.querySelector('.pick-input');
    if (!input) return;
    input.checked = !input.checked;
    card.classList.toggle('is-picked', input.checked);
    updateDock();
  });

  window.addEventListener('hashchange', function () {
    applyIds(readHashIds());
    updateDock({ silent: true });
  });

  /* ---------- 展开证据 ---------- */
  function toggleDetail(button) {
    var panel = document.getElementById(button.getAttribute('aria-controls'));
    if (!panel) return;
    var open = button.getAttribute('aria-expanded') === 'true';
    button.setAttribute('aria-expanded', open ? 'false' : 'true');
    panel.hidden = open;
    var label = button.querySelector('span');
    if (label) label.textContent = open ? '完整证据与冬季提示' : '收起证据与提示';
  }

  /* ---------- 选择清单弹层 ---------- */
  function buildSheet() {
    var picks = selectedInputs();
    var perPerson = ticketSum(picks);
    var pending = picks.length - picks.filter(function (input) { return ticketOf(input) !== null; }).length;
    var lines = [];
    sheetList.textContent = '';
    picks.forEach(function (input) {
      var card = input.closest('.spot');
      var name = card.querySelector('.name').textContent;
      var placeEl = card.querySelector('.media-place');
      var place = placeEl ? placeEl.textContent : (card.getAttribute('data-city') || '');
      var price = ticketOf(input);
      var priceText = price === null ? '票价待核实' : (price ? formatMoney(price) : '免费');
      var hours = parseFloat(card.getAttribute('data-hours')) || 0;

      var row = document.createElement('li');
      var nameWrap = document.createElement('span');
      nameWrap.className = 'sheet-name';
      nameWrap.appendChild(document.createTextNode(name));
      var sub = document.createElement('small');
      sub.textContent = place;
      nameWrap.appendChild(sub);
      var meta = document.createElement('span');
      meta.className = 'sheet-meta' + (price === null ? ' dim-pending' : '');
      meta.textContent = priceText + ' · ' + hours + ' 小时';
      row.appendChild(nameWrap);
      row.appendChild(meta);
      sheetList.appendChild(row);

      lines.push(name + '｜' + place + '｜' + priceText + '｜' + hours + ' 小时｜id:' + input.value);
    });

    plainText.textContent = lines.join('\n');
    copyLines.textContent = lines.length + ' 行';
    sheetCount.textContent = String(picks.length);
    sheetSub.textContent = '门票合计 ' + formatMoney(perPerson * people) +
      '（' + people + ' 人' + (pending ? '，' + pending + ' 个待核实未计入' : '') + '）';
    return lines;
  }

  function openSheet() {
    lastLines = buildSheet();
    if (typeof sheet.showModal === 'function') {
      if (!sheet.open) sheet.showModal();
    } else {
      sheet.setAttribute('open', 'open');
    }
    copyBtn.focus();
  }
  cta.addEventListener('click', openSheet);
  sheet.addEventListener('click', function (event) {
    if (event.target === sheet) sheet.close();
  });

  function legacyCopy(text) {
    var area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', 'readonly');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
    document.body.removeChild(area);
    if (!ok) throw new Error('copy failed');
  }
  copyBtn.addEventListener('click', function () {
    var text = lastLines.join('\n');
    if (!text) return;
    function done() { toast('已复制 ' + lastLines.length + ' 行清单'); }
    function fail() {
      plainText.focus();
      var range = document.createRange();
      range.selectNodeContents(plainText);
      var selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      toast('自动复制失败，已选中文本，请手动复制');
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, function () {
        try { legacyCopy(text); done(); } catch (err) { fail(); }
      });
    } else {
      try { legacyCopy(text); done(); } catch (err) { fail(); }
    }
  });

  /* ---------- 初始化 ---------- */
  applyIds(readHashIds());
  applySort();
  applyFilters();
  updateDock({ silent: true });
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    raise SystemExit(main())
