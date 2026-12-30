import os
import json
import re
from pathlib import Path
import xml.etree.ElementTree as ET
import requests
import glob
import datetime

# 配置
BLUEPRINTS_DIR = "blueprints"
OUTPUT_FILE = "index.json"
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")

def parse_size(size_str):
    """解析 '(13,13)' 格式的字符串"""
    try:
        clean = size_str.replace('(', '').replace(')', '')
        parts = clean.split(',')
        return int(parts[0]), int(parts[1])
    except:
        return 0, 0

def parse_full_xml_metadata(file_path):
    """
    [兜底模式专用] 完整解析 XML 文件。
    当数据库挂掉时，我们需要从这里获取 Name, Author, ID 等所有信息。
    """
    try:
        if not os.path.exists(file_path):
            return None

        tree = ET.parse(file_path)
        root = tree.getroot()
        extra_info = root.find("extraInfo")
        if extra_info is None:
            return None

        # 辅助函数：安全获取文本
        def get_text(node, tag, default=""):
            child = node.find(tag)
            return child.text if child is not None else default

        # 提取基础字段
        bp_id = get_text(extra_info, "BuildingID")
        if not bp_id:
            # 如果 XML 没 ID，尝试用文件名兜底
            bp_id = os.path.splitext(os.path.basename(file_path))[0]

        name = get_text(extra_info, "name", "Unnamed")
        author = get_text(extra_info, "author", "Unknown")

        category = get_text(extra_info, "category", "Custom")
        version = get_text(extra_info, "version", "1.0")
        tags = get_text(extra_info, "tags", "")

        # 提取 Size
        size_node = root.find("size")
        width, height = (0, 0)
        if size_node is not None:
            width, height = parse_size(size_node.text)

        # 提取 Mods
        mods = []
        mod_packages = extra_info.find("modPackages")
        if mod_packages is not None:
            for mod in mod_packages.findall("mod"):
                pkg_id = mod.find("packageId")
                if pkg_id is not None and pkg_id.text:
                    mods.append(pkg_id.text)

        return {
            "id": bp_id,
            "n": name,
            "a": author,
            "c": category,
            "v": version,
            "t": tags,
            "w": width,
            "h": height,
            "m": mods,
            # Fallback 模式下，统计数据只能为 0
            "s_l": 0, "s_d": 0, "s_dl": 0,
            "fe": 0  # 文件系统扫描默认非精选
        }
    except Exception as e:
        print(f"Error parsing XML {file_path}: {e}")
        return None

def fetch_from_database():
    """尝试从数据库获取数据"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise Exception("Missing Credentials")

    headers = {
        "Prefer": "count=exact",
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json"
    }

    print("🔌 Attempting to connect to Database...")
    # 只获取活跃的蓝图（包含精选和奖章状态）。Supabase REST 默认单次最多返回 1000 行，所以这里分页拉取。
    base_url = f"{SUPABASE_URL}/rest/v1/blueprints?select=id,name,author,category,tags,width,height,version,github_path,stat_likes,stat_dislikes,stat_added_to_library,created_at,updated_at,featured_blueprints(*),architectural_medals(*)&is_active=eq.true&order=created_at.desc,id.asc"

    page_size = 1000
    offset = 0
    all_records = []
    total = None
    ids = set()

    while True:
        url = f"{base_url}&limit={page_size}&offset={offset}"
        response = requests.get(url, headers=headers, timeout=10) # 设置超时防止卡死
        response.raise_for_status()
        batch = response.json()
        bounds, size = response.headers["Content-Range"].split("/")
        if total is None:
            total = int(size)
        if total != int(size) or not batch or bounds != f"{offset}-{offset+len(batch)-1}":
            raise ValueError("Incomplete blueprint list")
        all_records.extend(batch)
        ids.update(row["id"] for row in batch)
        offset += len(batch)
        if offset != len(ids) or offset > total:
            raise ValueError("Inconsistent blueprint list")
        if offset == total:
            break

    return all_records

def scan_filesystem_fallback():
    """[防御策略] 文件系统扫描模式"""
    print("⚠️  Starting Filesystem Scan (Fallback Mode)...")

    search_path = os.path.join(BLUEPRINTS_DIR, "**/*.xml")
    files = glob.glob(search_path, recursive=True)
    # 排除 .cleanup
    files = [f for f in files if '.cleanup' not in f]

    blueprints = []
    for f in files:
        data = parse_full_xml_metadata(f)
        if data:
            # 补全路径字段 (统一正斜杠)
            data["p"] = f.replace("\\", "/")
            # 补全时间字段 (Fallback 模式用当前时间)
            now_iso = datetime.datetime.utcnow().isoformat() + "Z"
            data["dt"] = now_iso
            data["ut"] = now_iso
            blueprints.append(data)

    return blueprints

def agreement_version():
    def read_version(filename, marker):
        text = Path(filename).read_text(encoding="utf-8-sig")
        matches = [line[len(marker):].strip() for line in text.splitlines() if line.startswith(marker)]
        if len(matches) != 1 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", matches[0]):
            raise ValueError(f"Missing or invalid agreement version in {filename}")
        parts = tuple(map(int, matches[0].split(".")))
        if not any(parts) or max(parts) > 2147483647:
            raise ValueError(f"Invalid agreement version in {filename}")
        return matches[0]

    version = read_version("USER_AGREEMENT_CN.md", "**版本：**")
    if version != read_version("USER_AGREEMENT.md", "**Version:**"):
        raise ValueError("Chinese and English agreement versions must match")
    return version


def index_unchanged(candidate):
    # 保留原文件及生成时间。版本、来源、统计、顺序和所有公开字段均参与比较。
    try:
        with open(OUTPUT_FILE, encoding="utf-8") as source:
            previous = json.load(source)
    except (FileNotFoundError, ValueError):
        return False
    if not isinstance(previous, dict):
        return False
    old = previous.get("agreementVersion")
    if old and tuple(map(int, old.split("."))) > tuple(map(int, candidate["agreementVersion"].split("."))):
        raise ValueError("Agreement version cannot decrease")
    if not previous.pop("generated_at", None):
        return False
    return previous == candidate


def main():
    version = agreement_version()
    print("🚀 Starting index generation...")
    final_list = []
    source_mode = "unknown"

    try:
        # --- PLAN A: 数据库模式 ---
        db_records = fetch_from_database()
        print(f"✅ Database connected. Found {len(db_records)} active records.")
        source_mode = "database"

        for record in db_records:
            file_path = record.get("github_path", "")
            if not os.path.exists(file_path):
                raise ValueError("Missing XML in checkout")

            # 仅解析 Mods (因为 DB 里没有)
            # 复用 parse_full_xml_metadata 获取 mods，虽然有点浪费但代码复用性高
            # 或者只提取 mods 部分
            xml_data = parse_full_xml_metadata(file_path)
            mods_list = xml_data["m"] if xml_data else []

            # 检查是否精选
            is_featured = False
            if record.get("featured_blueprints") and len(record["featured_blueprints"]) > 0:
                is_featured = True

            # 检查是否有建筑学奖章
            is_medal = False
            if record.get("architectural_medals") and len(record["architectural_medals"]) > 0:
                is_medal = True

            entry = {
                "id": record["id"],
                "n": record["name"],
                "a": record["author"],
                "c": record["category"],
                "v": record["version"],
                "t": record["tags"],
                "w": record["width"],
                "h": record["height"],
                "m": mods_list,
                "p": file_path,
                "s_l": record.get("stat_likes", 0),
                "s_d": record.get("stat_dislikes", 0),
                "s_dl": record.get("stat_added_to_library", 0),
                "dt": record["created_at"],
                "ut": record.get("updated_at", record["created_at"]), # 新增：更新时间
                "fe": 1 if is_featured else 0,  # 精选状态
                "am": 1 if is_medal else 0      # 奖章状态
            }
            final_list.append(entry)

    except Exception as e:
        # 在线生成不能在数据库故障时把已下架的 XML 重新放回公开索引。
        if os.environ.get("GITHUB_ACTIONS") or SUPABASE_URL or SUPABASE_KEY:
            raise
        # 仅离线无凭据的本地扫描允许 XML 回退。
        print(f"❌ Database connection failed: {e}")
        print("🛡️  Activating Defense Strategy: Fallback to Filesystem Scan")

        final_list = scan_filesystem_fallback()
        source_mode = "filesystem_fallback"

    # 生成文件
    output_data = {
        "version": "1.2",
        "agreementVersion": version,
        "mode": source_mode, # 标记数据来源，方便客户端判断
        "count": len(final_list),
        "blueprints": final_list
    }

    if index_unchanged(output_data):
        print(f"Index unchanged. Kept {len(final_list)} records and original generated_at.")
        return

    output_data["generated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(output_data, f, ensure_ascii=False, separators=(',', ':'))

    print(f"✅ Generated {OUTPUT_FILE} successfully.")
    print(f"   Mode: {source_mode}")
    print(f"   Count: {len(final_list)}")

if __name__ == "__main__":
    main()
