#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
博主监控 + 飞书推送脚本
监控指定微博/抖音博主的更新，发现新内容自动推送到飞书

用法:
  1. 先配置 conf/bloggers.yaml（博主信息）
  2. 设置飞书 webhook
  3. 运行: python blogger_monitor.py

  定时运行（每30分钟）:
  crontab -e
  */30 * * * * cd /path/to/mediacrawler && source venv/bin/activate && python blogger_monitor.py >> logs/monitor.log 2>&1
"""

import asyncio
import json
import os
import sys
import time
import yaml
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import httpx

# ============================================================
# 配置区
# ============================================================

# 项目根目录
BASE_DIR = Path(__file__).parent

# 博主配置文件
BLOGGERS_CONFIG = BASE_DIR / "conf" / "bloggers.yaml"

# 已推送记录保存文件（用于去重）
STATE_FILE = BASE_DIR / "data" / "monitor_state.json"

# 飞书 Webhook URL（替换为你的）
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "")

# 数据保存目录（MediaCrawler 输出目录）
DATA_DIR = BASE_DIR / "data"


# ============================================================
# 博主配置格式说明
# ============================================================
#
# conf/bloggers.yaml 格式:
#
# feishu_webhook: "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"  # 可选，也可用环境变量
#
# bloggers:
#   - name: "博主1"                    # 显示名称
#     platform: "weibo"               # 平台: weibo / douyin
#     creator_id: "5756404150"        # 微博UID 或 抖音sec_user_id/主页URL
#     enabled: true                   # 是否启用
#
#   - name: "博主2"
#     platform: "douyin"
#     creator_id: "MS4wLjABAAAATJPY7LAlaa5X-c8uNdWkvz0jUGgpw4eeXIwu_8BhvqE"
#     enabled: true
#
# 如何获取 creator_id:
#   微博: 打开博主主页 URL -> https://weibo.com/u/5756404150  -> UID 就是 5756404150
#   抖音: 打开博主主页 -> URL 中的 sec_uid 参数 -> 复制参数值


def load_config() -> dict:
    """加载博主配置"""
    if not BLOGGERS_CONFIG.exists():
        print(f"[错误] 博主配置文件不存在: {BLOGGERS_CONFIG}")
        print(f"请创建该文件，格式见脚本注释")
        sys.exit(1)

    with open(BLOGGERS_CONFIG, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    return config


def load_state() -> dict:
    """加载已推送记录"""
    if STATE_FILE.exists():
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                return {}
    return {}


def save_state(state: dict):
    """保存已推送记录"""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_seen_ids(state: dict, platform: str, creator_id: str) -> set:
    """获取已推送过的内容ID集合"""
    key = f"{platform}:{creator_id}"
    return set(state.get(key, []))


def mark_seen(state: dict, platform: str, creator_id: str, post_id: str):
    """标记内容为已推送"""
    key = f"{platform}:{creator_id}"
    if key not in state:
        state[key] = []
    if post_id not in state[key]:
        state[key].append(post_id)
    # 只保留最近 500 条
    if len(state[key]) > 500:
        state[key] = state[key][-500:]


def parse_weibo_id_from_url(url: str) -> str:
    """从微博链接提取 note_id"""
    # https://m.weibo.cn/detail/4982041758140155
    if "/detail/" in url:
        return url.split("/detail/")[-1].split("?")[0].split("#")[0]
    return url


def parse_douyin_id_from_url(url: str) -> str:
    """从抖音链接提取 aweme_id"""
    # https://www.douyin.com/video/7525538910311632128
    if "/video/" in url:
        return url.split("/video/")[-1].split("?")[0].split("#")[0]
    return url


def read_output_files(platform: str, creator_id: str) -> List[dict]:
    """读取 MediaCrawler 输出文件中的内容"""
    results = []

    # JSONL 格式（默认）
    jsonl_dir = DATA_DIR / platform / "jsonl"
    if jsonl_dir.exists():
        for f in sorted(jsonl_dir.glob("creator_contents_*.jsonl"), reverse=True):
            with open(f, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            results.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue

    # JSON 格式
    json_dir = DATA_DIR / platform / "json"
    if json_dir.exists():
        for f in sorted(json_dir.glob("creator_contents_*.json"), reverse=True):
            with open(f, "r", encoding="utf-8") as fh:
                try:
                    data = json.load(fh)
                    if isinstance(data, list):
                        results.extend(data)
                except json.JSONDecodeError:
                    continue

    # CSV 格式
    csv_dir = DATA_DIR / platform / "csv"
    if csv_dir.exists():
        import csv as csv_lib
        for f in sorted(csv_dir.glob("creator_contents_*.csv"), reverse=True):
            with open(f, "r", encoding="utf-8-sig") as fh:
                reader = csv_lib.DictReader(fh)
                for row in reader:
                    results.append(dict(row))

    return results


def get_new_posts(platform: str, creator_id: str, seen_ids: set) -> List[dict]:
    """获取新发布的帖子/视频"""
    all_posts = read_output_files(platform, creator_id)

    new_posts = []
    for post in all_posts:
        if platform == "weibo":
            post_id = parse_weibo_id_from_url(post.get("note_url", "")) or post.get("note_id", "")
        elif platform == "douyin":
            post_id = parse_douyin_id_from_url(post.get("aweme_url", "")) or post.get("aweme_id", "")
        else:
            post_id = str(post.get("id", ""))

        if post_id and post_id not in seen_ids:
            post["_id"] = post_id
            new_posts.append(post)

    return new_posts


def format_feishu_message(platform: str, blogger_name: str, posts: List[dict]) -> dict:
    """格式化飞书消息（支持最多10条新内容的卡片消息）"""
    if not posts:
        return {}

    emoji = {"weibo": "🔴", "douyin": "🎵"}
    icon = emoji.get(platform, "📢")
    platform_name = {"weibo": "微博", "douyin": "抖音"}.get(platform, platform)

    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    # 最多显示 10 条
    display_posts = posts[:10]
    content_lines = [f"{icon} <b>{blogger_name}</b> 在 <b>{platform_name}</b> 更新了 {len(posts)} 条内容：\n"]

    for i, post in enumerate(display_posts):
        if platform == "weibo":
            title = post.get("content", "")[:80]
            url = post.get("note_url", "")
            create_time = post.get("create_date_time", "")
            likes = post.get("liked_count", "0")
            comments = post.get("comments_count", "0")
            content_lines.append(f"{i+1}. 📝 {title}")
            content_lines.append(f"   👍 {likes}  💬 {comments}  🕐 {create_time}")
        elif platform == "douyin":
            title = post.get("title", "")[:80]
            url = post.get("aweme_url", "")
            create_time = datetime.fromtimestamp(post.get("create_time", 0)).strftime("%Y-%m-%d %H:%M") if post.get("create_time") else ""
            likes = post.get("liked_count", "0")
            comments = post.get("comment_count", "0")
            content_lines.append(f"{i+1}. 🎬 {title}")
            content_lines.append(f"   👍 {likes}  💬 {comments}  🕐 {create_time}")
        else:
            title = post.get("title") or post.get("content", "")[:80]
            url = ""
            content_lines.append(f"{i+1}. {title}")

        if url:
            content_lines.append(f"   链接: {url}")

        content_lines.append("")

    if len(posts) > 10:
        content_lines.append(f"... 还有 {len(posts) - 10} 条未显示")

    content_lines.append(f"\n🕐 检测时间: {now}")

    content = "\n".join(content_lines)

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"{icon} 博主更新通知 - {blogger_name}"
                },
                "template": "blue"
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": content
                }
            ]
        }
    }


async def send_feishu(webhook: str, message: dict) -> bool:
    """发送飞书消息"""
    if not webhook:
        print("[警告] 未配置飞书 Webhook，跳过推送")
        return False

    if not message:
        return False

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(webhook, json=message)
            result = resp.json()
            if result.get("code") == 0:
                print(f"[成功] 飞书推送成功")
                return True
            else:
                print(f"[失败] 飞书推送失败: {result}")
                return False
    except Exception as e:
        print(f"[错误] 飞书推送异常: {e}")
        return False


# 存储各平台 Cookie 的文件路径
COOKIE_FILES = {
    "wb": BASE_DIR / "data" / "weibo_cookie_str.txt",
    "dy": BASE_DIR / "data" / "douyin_cookie_str.txt",
}


def load_cookie_str(platform_short: str) -> str:
    """从文件加载 Cookie 字符串"""
    cookie_file = COOKIE_FILES.get(platform_short)
    if cookie_file and cookie_file.exists():
        with open(cookie_file, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def save_cookies_from_persistent_context(platform_short: str, user_data_dir: str) -> bool:
    """
    从 Playwright 持久化浏览器上下文中提取 Cookie 并保存到 cookie_str.txt 文件
    在 MediaCrawler 子进程完成（QR 登录）后调用，将浏览器中保存的 Cookie 导出
    """
    if platform_short not in COOKIE_FILES:
        return False
    target_file = COOKIE_FILES[platform_short]
    if not user_data_dir or not os.path.isdir(user_data_dir):
        print(f"[Cookie] 持久化目录不存在: {user_data_dir}")
        return False

    try:
        from playwright.sync_api import sync_playwright
        cookie_str = None
        with sync_playwright() as p:
            browser = p.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=True,
            )
            # 打开 Cookie 域名页面以获取该域下的 Cookie
            page = browser.new_page()

            if platform_short == "wb":
                page.goto("https://m.weibo.cn")
            elif platform_short == "dy":
                page.goto("https://www.douyin.com")
            else:
                page.goto("https://m.weibo.cn")

            page.wait_for_timeout(2000)
            cookies = browser.cookies()
            if cookies:
                # 按域名筛选核心 Cookie
                if platform_short == "wb":
                    domains = ["weibo.cn", "weibo.com", "sina.com.cn"]
                else:
                    domains = ["douyin.com", "amemv.com"]

                filtered = [c for c in cookies if any(d in c.get("domain", "") for d in domains)]
                if not filtered:
                    filtered = cookies  # 保底全部使用

                cookie_parts = [f'{c["name"]}={c["value"]}' for c in filtered]
                cookie_str = "; ".join(cookie_parts)

            browser.close()

        if cookie_str:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            with open(target_file, "w", encoding="utf-8") as f:
                f.write(cookie_str)
            print(f"[Cookie] 已保存 {len(cookie_str)} 字节到 {target_file.name}")
            return True
        else:
            print(f"[Cookie] 未能获取到 Cookie")
            return False
    except Exception as e:
        print(f"[Cookie] 保存失败: {e}")
        return False


async def crawl_blogger(platform: str, creator_id: str) -> bool:
    """调用 MediaCrawler 爬取指定博主的内容"""
    platform_short = {"weibo": "wb", "douyin": "dy"}.get(platform, platform)
    print(f"\n[爬取] 平台={platform}, creator_id={creator_id}")

    # 持久化用户数据目录（Playwright 保存 Cookie 的地方）
    PERSISTENT_DIRS = {
        "wb": BASE_DIR / "browser_data" / "wb_user_data_dir",
        "dy": BASE_DIR / "browser_data" / "dy_user_data_dir",
    }

    # 加载已缓存的 Cookie
    cookie_str = load_cookie_str(platform_short)
    login_type = "cookie" if cookie_str else "qrcode"
    used_qrcode = (login_type == "qrcode")

    # 构建命令行参数
    cmd = [
        sys.executable, "main.py",
        "--platform", platform_short,
        "--crawler-type", "creator",
        "--creator-id", creator_id,
        "--lt", login_type,
        "--save-data-option", "jsonl",
        "--headless", "false",
        "--get-comment", "false",
        "--crawler-max-notes-count", "5",        # 每次只爬最新5条（约3天内的内容）
    ]

    # 如果有 Cookie，追加到命令
    env = os.environ.copy()
    if cookie_str:
        cmd.extend(["--cookies", cookie_str])
        print(f"[登录] 使用 Cookie 登录 ({platform})")
    else:
        print(f"[登录] 使用二维码登录 ({platform})")

    # 禁用 CDP 模式（避免 60 秒超时等待）
    env["ENABLE_CDP_MODE"] = "false"

    print(f"[命令] {' '.join(cmd)}")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=BASE_DIR,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stdout, stderr = await proc.communicate()

    if proc.returncode == 0:
        print(f"[完成] 爬取成功")
        # 如果是 QR 登录，立即保存 Cookie 以便后续使用
        if used_qrcode:
            user_data_dir = str(PERSISTENT_DIRS.get(platform_short, ""))
            if user_data_dir:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, save_cookies_from_persistent_context, platform_short, user_data_dir)
        return True
    else:
        print(f"[失败] 爬取失败 (exit code={proc.returncode})")
        stderr_text = stderr.decode('utf-8', errors='replace') if stderr else ""
        if stderr_text:
            # 只打印最后关键错误，避免刷屏
            error_lines = [l for l in stderr_text.split('\n') if 'ERROR' in l or 'Error' in l or 'error' in l]
            for line in error_lines[-3:]:
                print(f"  {line.strip()}")
        return False


async def process_blogger(blogger: dict, state: dict, webhook: str):
    """处理单个博主的监控"""
    name = blogger.get("name", "未知")
    platform = blogger.get("platform", "")
    creator_id = blogger.get("creator_id", "")
    enabled = blogger.get("enabled", True)

    if not enabled:
        print(f"\n[跳过] {name} 未启用")
        return

    if not platform or not creator_id:
        print(f"\n[跳过] {name} 配置不完整")
        return

    print(f"\n{'='*50}")
    print(f"[开始] 监控: {name} ({platform})")

    # 1. 爬取博主内容
    success = await crawl_blogger(platform, creator_id)
    if not success:
        print(f"[跳过] {name} 爬取失败，跳过检查新内容")
        return

    # 2. 检查新内容
    seen_ids = get_seen_ids(state, platform, creator_id)
    new_posts = get_new_posts(platform, creator_id, seen_ids)

    if not new_posts:
        print(f"[结果] {name}: 没有新内容")
        return

    print(f"[结果] {name}: 发现 {len(new_posts)} 条新内容")

    # 3. 发送飞书通知
    message = format_feishu_message(platform, name, new_posts)
    if message:
        await send_feishu(webhook, message)

    # 4. 记录已推送的内容 ID
    for post in new_posts:
        mark_seen(state, platform, creator_id, post.get("_id", ""))


async def main():
    print(f"{'='*60}")
    print(f"博主监控 - MediaCrawler + 飞书推送")
    print(f"启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*60}")

    # 加载配置
    config = load_config()

    # 飞书 Webhook 地址
    webhook = config.get("feishu_webhook", "") or FEISHU_WEBHOOK_URL
    if not webhook:
        print("[警告] 未配置飞书 Webhook！")
        print("请在 conf/bloggers.yaml 中设置 feishu_webhook，或设置环境变量 FEISHU_WEBHOOK_URL")

    # 加载已推送状态
    state = load_state()

    # 逐个处理博主
    bloggers = config.get("bloggers") or []
    if not bloggers:
        print("[错误] 博主列表为空，请在 conf/bloggers.yaml 中配置 bloggers")

    for blogger in bloggers:
        await process_blogger(blogger, state, webhook)

    # 保存状态
    save_state(state)
    print(f"\n{'='*60}")
    print(f"[完成] 监控结束")
    print(f"{'='*60}")


if __name__ == "__main__":
    asyncio.run(main())
