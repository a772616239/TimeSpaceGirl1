#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
real_shots.py —— 用**实机竖版截图**出 Play 手机截图（1080×1920）。

存在的理由：线上那 6 张是 1024×520 横版拼装图（两侧 AI 重绘 + 中间小实机框），
① 竖版游戏的截图位里是横条，面积浪费一半；② 6 张同一模板，看着像一张图重复 6 次；
③ 图注里写「7×7」，游戏是 9 格 5 席，属事实错误（Play 误导 + 装完即卸）。
这个脚本只做三件事：切掉底部世界聊天 → 顶部按宽满幅放大 → 下方接实心标题带。

与 fusion_shots.py / shared 的区别：不拼角色、不用 AI 底图、不压字到画面上。
版面是「真画面 + 下方独立字带」，所以永远不存在字被聊天行糊穿的问题。

用法：
    python3 scripts/aso/real_shots.py --spec data_aso/assets/shots_real.json \
        --out data_aso/derived/REAL --locales en-US pt-BR
"""
import argparse
import json
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageFilter

ROOT = Path(__file__).resolve().parents[2]

CANVAS_W = 1080
CANVAS_H = 1920
BAND_BG = (13, 10, 19)
ACCENT = (255, 201, 120)
WHITE = (245, 245, 248)
MUTED = (150, 148, 160)

FONTS = {
    "en-US": ["/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/System/Library/Fonts/Helvetica.ttc"],
    "pt-BR": ["/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/System/Library/Fonts/Helvetica.ttc"],
    "zh-CN": ["/System/Library/Fonts/STHeiti Medium.ttc"],
    "zh-TW": ["/System/Library/Fonts/STHeiti Medium.ttc"],
    "ja-JP": ["/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
              "/System/Library/Fonts/Hiragino Sans GB.ttc"],
}


def load_font(locale: str, size: int):
    for p in FONTS.get(locale, FONTS["en-US"]):
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


def crop_gameplay(img: Image.Image, top: float, bottom: float) -> Image.Image:
    """按归一化比例切掉顶/底（底部必切世界聊天）。"""
    w, h = img.size
    y0 = int(round(h * top))
    y1 = int(round(h * bottom))
    y1 = max(y0 + 10, min(y1, h))
    return img.crop((0, y0, w, y1))


def sharpen(img: Image.Image, amount: float = 1.35) -> Image.Image:
    """源图只有 ~600px 宽，放到 1080 会软；轻量 USM 补一点，不要过（过会出一圈白边）。"""
    if amount <= 1.0:
        return img
    return img.filter(ImageFilter.UnsharpMask(radius=1.6, percent=int(90 * (amount - 1)), threshold=2))


def wrap(draw, text: str, font, max_w: int):
    """按像素宽度折行；拉丁按词、CJK 按字。"""
    words = text.split(" ") if " " in text else list(text)
    joiner = " " if " " in text else ""
    lines, cur = [], ""
    for wd in words:
        cand = (cur + joiner + wd).strip() if cur else wd
        if draw.textlength(cand, font=font) <= max_w or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = wd
    if cur:
        lines.append(cur)
    return lines


def build_one(locale: str, shot: dict, out_path: Path) -> dict:
    src = ROOT / shot["src"]
    img = Image.open(src).convert("RGB")
    top = shot.get("crop_top", 0.0)
    bottom = shot.get("crop_bottom", 1.0)
    game = crop_gameplay(img, top, bottom)

    # 顶部按宽满幅缩放到 1080，高按源比例 ⇒ 不裁宽度、不丢画面
    gw, gh = game.size
    scale = CANVAS_W / gw
    gh2 = int(round(gh * scale))
    game = game.resize((CANVAS_W, gh2), Image.LANCZOS)
    game = sharpen(game, shot.get("sharpen", 1.35))

    band_h = CANVAS_H - gh2
    canvas = Image.new("RGB", (CANVAS_W, CANVAS_H), BAND_BG)
    canvas.paste(game, (0, 0))

    draw = ImageDraw.Draw(canvas)
    # 画面与字带之间一道暖色细线，把「真画面」和「文案」分隔开
    draw.rectangle([0, gh2, CANVAS_W, gh2 + 4], fill=ACCENT)

    cap = shot["captions"][locale]
    kicker = shot["kickers"][locale]

    kf = load_font(locale, max(28, int(band_h * 0.062)))
    tf = load_font(locale, max(44, int(band_h * 0.112)))

    pad = 72
    max_w = CANVAS_W - pad * 2
    x = pad

    # 先量后画：整块文字（kicker + 标题）在字带里垂直居中，
    # 否则字带高的图（比如源图裁得多）中段会空出一大块，看着像忘了写东西。
    lines = wrap(draw, cap, tf, max_w)[:3]
    line_h = int(tf.size * 1.22)
    block_h = int(kf.size * 1.9) + line_h * len(lines)
    y = gh2 + max(int(band_h * 0.12), (band_h - block_h) // 2)

    # kicker：字距拉开，小字号
    kx = x
    for ch in kicker.upper():
        draw.text((kx, y), ch, font=kf, fill=ACCENT)
        kx += draw.textlength(ch, font=kf) + max(2, int(kf.size * 0.10))
    y += int(kf.size * 1.9)

    lines = wrap(draw, cap, tf, max_w)[:3]
    for ln in lines:
        draw.text((x, y), ln, font=tf, fill=WHITE)
        y += int(tf.size * 1.22)

    # 底部一条极轻的品牌行，避免字带显空（不写数字、不写品类词，免得又是错口径）
    bf = load_font(locale, max(24, int(band_h * 0.045)))
    draw.text((pad, CANVAS_H - int(band_h * 0.13)), shot.get("footer", {}).get(locale, ""),
              font=bf, fill=MUTED)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, "PNG", optimize=True)
    return {"file": out_path.name, "game_h": gh2, "band_h": band_h, "lines": len(lines), "locale": locale}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default="data_aso/assets/shots_real.json")
    ap.add_argument("--out", default="data_aso/derived/REAL")
    ap.add_argument("--locales", nargs="+", default=["en-US", "pt-BR"])
    args = ap.parse_args()

    spec = json.loads((ROOT / args.spec).read_text(encoding="utf-8"))
    out_dir = ROOT / args.out
    index = {"spec": args.spec, "canvas": [CANVAS_W, CANVAS_H], "locales": {}}

    for shot in spec["shots"]:
        if not (ROOT / shot["src"]).exists():
            print(f"[skip] 源图不存在: {shot['src']}", file=sys.stderr)
            continue
        for locale in args.locales:
            if locale not in shot["captions"]:
                continue
            name = f"{shot['slug']}_{locale}.png"
            meta = build_one(locale, shot, out_dir / locale / name)
            meta["caption"] = shot["captions"][locale]
            meta["src"] = shot["src"]
            index["locales"].setdefault(locale, []).append(meta)
            print(f"[ok] {locale:6} {name}  game_h={meta['game_h']} band={meta['band_h']}")

    (out_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n写入 {out_dir}/index.json")


if __name__ == "__main__":
    main()
