#!/usr/bin/env python3
"""给没配过图床的用户用的配置引导。

    setup_image_host.py                      # 打印小白配置步骤和申请链接
    setup_image_host.py --provider imgbb     # 看备用图床的步骤
    setup_image_host.py --save               # 保存密钥（终端里隐藏输入，也可从标准输入读）
    setup_image_host.py --save --provider imgbb
    setup_image_host.py --save --provider cloudinary --cloud-name <Cloud name> --api-key <API Key>
                                             # 再输入 API Secret；也可以只输入一整行
                                             # cloudinary://<API Key>:<API Secret>@<Cloud name>

--save 会先校验密钥，再传一张 1 像素测试图走通上传，都通过才写入
~/.weiwuming/image-host.json。密钥只从标准输入读，避免留在命令行历史和进程列表里，
脚本也不会把它打印出来。Cloudinary 的 Cloud name 和 API Key 不算机密，可以放在命令行参数里。

退出码: 0 成功 / 1 密钥无效或输入有误 / 2 网络或图床不可用。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import upload_image

GUIDES: dict[str, dict[str, Any]] = {
    "superbed": {
        "role": "推荐",
        "why": "支持微信扫码登录，有中文界面；免费 500 MB，每小时可传 100 张。",
        "steps": [
            "打开 https://www.superbed.cn/login ，点「微信扫码登录」。不用微信的话，点页面底部「立即注册」用邮箱注册。",
            "登录后打开 https://www.superbed.cn/dashboard/settings ，找到「API密钥管理」，生成并复制 API Key。",
        ],
    },
    "imgbb": {
        "role": "备用",
        "why": "海外老牌图床，单张最大 32 MB。聚合图床用不了时再换它；页面是英文，需要邮箱注册。",
        "steps": [
            "打开 https://imgbb.com/signup 注册账号并登录。",
            "打开 https://api.imgbb.com/ ，点「Get API key」，复制显示的 API key。",
        ],
    },
    "cloudinary": {
        "role": "备用（海外）",
        "why": (
            "大公司的老牌图片服务，免费每月 25 个额度（1 个额度约等于 1 GB 存储或 1 GB 流量），单张最大 10 MB，"
            "不用绑卡。服务器在海外，国内部分网络（尤其移动）可能打不开，配好后先在公众号里试一张。"
        ),
        "steps": [
            "打开 https://cloudinary.com/users/register_free 注册账号（可以用 Google / GitHub 账号直接登录）。",
            "登录后打开 https://console.cloudinary.com/settings/api-keys （也就是控制台左下角 Settings → API Keys），"
            "记下 Cloud name、API Key，再点 API Secret 旁边的眼睛图标显示并复制 API Secret。",
        ],
    },
}

LABELS = {**{name: info["label"] for name, info in upload_image.TOKEN_PROVIDERS.items()}, "cloudinary": "Cloudinary"}

# 1x1 透明 PNG，只用来走通一次真实上传
TEST_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def script_command(provider: str) -> str:
    command = f'python "{Path(__file__).resolve()}" --save --provider {provider}'
    if provider == "cloudinary":
        command += " --cloud-name <Cloud name> --api-key <API Key>"
    return command


def print_guide(provider: str) -> None:
    guide = GUIDES[provider]
    label = LABELS[provider]
    print("【图床是什么】")
    print("把图片放到网上、换来一个网址的地方。公众号后台只认网址，认不出你电脑里的图片，")
    print("所以书封、人物照要先传到图床，文章里才显示得出来。")
    print()
    print(f"【{guide['role']}：{label}】{guide['why']}")
    print()
    for index, step in enumerate(guide["steps"], start=1):
        print(f"第 {index} 步：{step}")
    print(f"第 {len(guide['steps']) + 1} 步：保存密钥，二选一：")
    if provider == "cloudinary":
        print("  · 用 AI 助手排版的，把 Cloud name、API Key、API Secret 三项发给它，它会帮你存好。")
        print("  · 想自己操作的，把下面命令里的 <Cloud name>、<API Key> 换成你的值，在终端运行，")
        print("    再粘贴 API Secret 后回车（输入时看不到字符，是正常的）：")
    else:
        print("  · 用 AI 助手排版的，把密钥发给它，它会帮你存好。")
        print(f"  · 想自己操作的，在终端运行下面这条命令，粘贴密钥后回车（输入时看不到字符，是正常的）：")
    print(f"    {script_command(provider)}")
    print()
    print("【请注意】")
    print("· 密钥相当于这个图床账号的上传钥匙，只存在你自己电脑上，不要发到公开场合；泄露了可以回到第 2 步的页面重新生成。")
    print("· 传上去的图片任何人拿到网址都能看，不要传隐私图片。")
    print("· 这是别人运营的第三方服务，额度和规则可能调整，原图请自己留一份。")


def read_token(prompt: str = "粘贴密钥后回车（输入时看不到字符）：") -> str:
    if sys.stdin is not None and sys.stdin.isatty():
        raw = getpass.getpass(prompt)
    else:
        raw = sys.stdin.read()
    return raw.strip().lstrip("﻿").strip()


def verify_public_url(url: str) -> str | None:
    """确认图片网址真的打得开。返回问题描述，没问题返回 None。"""
    request = urllib.request.Request(url, headers={"User-Agent": upload_image.TOKEN_USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            content_type = response.headers.get("Content-Type", "")
    except (urllib.error.URLError, TimeoutError) as exc:
        return f"打不开（{getattr(exc, 'reason', exc)}）"
    if not content_type.startswith("image/"):
        return f"返回的不是图片（{content_type or '没有类型'}）"
    return None


def trial_upload(config: dict[str, Any]) -> str:
    uploader = upload_image.cloudinary_upload if "cloud_name" in config else upload_image.token_upload
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "weiwuming-setup-test.png"
        path.write_bytes(TEST_PNG)
        return uploader(config, str(path))


def write_config(provider: str, fields: dict[str, str]) -> str | None:
    """写入配置，保留其他后端的设置。返回被替换掉的默认后端。"""
    config_file = upload_image.CONFIG_FILE
    existing: dict[str, Any] = {}
    if config_file.exists():
        # 解析失败时绝不能覆盖：里面可能有用户别的凭据
        existing = json.loads(config_file.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            raise ValueError("顶层不是 JSON 对象")
    previous = existing.get("backend")
    section = existing.get(provider)
    section = section if isinstance(section, dict) else {}
    existing[provider] = {**section, **fields}
    existing["backend"] = provider

    config_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_file.with_name(config_file.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(json.dumps(existing, ensure_ascii=False, indent=2) + "\n")
    os.replace(temporary, config_file)
    return previous if isinstance(previous, str) and previous != provider else None


def cloudinary_config(secret: str, cloud_name: str | None, api_key: str | None) -> dict[str, str]:
    """组出 Cloudinary 配置：粘贴的是整行 cloudinary://… 就直接解析，否则把它当 API Secret。"""
    if secret.lower().startswith(("cloudinary://", "cloudinary_url=")):
        return upload_image.parse_cloudinary_url(secret)
    config = {"cloud_name": (cloud_name or "").strip(), "api_key": (api_key or "").strip(), "api_secret": secret}
    missing = upload_image.cloudinary_missing_keys(config)
    if missing:
        raise upload_image.CloudinaryError(
            "缺少 " + "、".join(missing) + "。请在命令里带上 --cloud-name 和 --api-key，再粘贴 API Secret。"
        )
    upload_image.cloudinary_validate(config)
    return config


def save(provider: str, cloud_name: str | None = None, api_key: str | None = None) -> int:
    label = LABELS[provider]
    prompt = "粘贴 API Secret 后回车（输入时看不到字符）：" if provider == "cloudinary" else "粘贴密钥后回车（输入时看不到字符）："
    token = read_token(prompt)
    if not token or any(char.isspace() for char in token):
        print("✗ 没读到有效的密钥。请确认只复制了密钥本身，中间没有空格或换行。", file=sys.stderr)
        return 1

    if provider == "cloudinary":
        try:
            config: dict[str, Any] = cloudinary_config(token, cloud_name, api_key)
        except upload_image.CloudinaryError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return 1
        fields = dict(config)
        check, auth_error, host_error = upload_image.check_cloudinary, upload_image.CloudinaryAuthError, upload_image.CloudinaryError
    else:
        config = {"provider": provider, "token": token}
        fields = {"token": token}
        check, auth_error, host_error = upload_image.check_token, upload_image.TokenAuthError, upload_image.TokenHostError
    try:
        check(config)
        public_url = trial_upload(config)
    except auth_error as exc:
        print(f"✗ {exc}配置没有保存。请回到申请页面重新复制一次。", file=sys.stderr)
        return 1
    except host_error as exc:
        print(f"✗ 没能走通上传，配置没有保存：{exc}", file=sys.stderr)
        return 2

    try:
        previous = write_config(provider, fields)
    except (OSError, ValueError) as exc:
        print(f"✗ 上传没问题，但写不了配置文件 {upload_image.CONFIG_FILE}：{exc}", file=sys.stderr)
        print("  文件没有改动。如果它已损坏，请修好或移走后再运行一次。", file=sys.stderr)
        return 2

    print(f"✓ {label} 配置成功，测试图已上传。")
    print(f"  配置文件：{upload_image.CONFIG_FILE}")
    if previous:
        print(f"  默认图床已从 {previous} 切换为 {provider}。")
    problem = verify_public_url(public_url)
    if problem:
        print(f"⚠ 测试图的网址暂时{problem}，可能是当前网络或代理的原因：{public_url}", file=sys.stderr)
        print("  配置已保存。如果粘贴进公众号后图片也显示不出来，请换备用图床。", file=sys.stderr)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="配置谓无名排版用的图床")
    parser.add_argument("--provider", choices=sorted(GUIDES), default="superbed")
    parser.add_argument("--save", action="store_true", help="校验并保存密钥（从终端或标准输入读取）")
    parser.add_argument("--cloud-name", help="Cloudinary 的 Cloud name（不是机密）")
    parser.add_argument("--api-key", help="Cloudinary 的 API Key（不是机密；API Secret 从终端或标准输入读）")
    args = parser.parse_args()
    if args.save:
        return save(args.provider, args.cloud_name, args.api_key)
    print_guide(args.provider)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
