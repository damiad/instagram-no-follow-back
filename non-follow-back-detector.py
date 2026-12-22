import json
import webbrowser
import time
import glob
import os
import re
import zipfile

# Config:
# Number of oldest non-followers to skip from opening in tabs
skip_oldest_followers = 0
    
# Maximum number of tabs to open in the browser
max_tabs_to_open = 37
# End Config

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

EXPORT_PATHS = [
    os.path.join(SCRIPT_DIR, 'connections/followers_and_following'),
    os.path.join(SCRIPT_DIR, 'followers_and_following'),
]

def _zip_has_export_files(zip_path):
    """Return True if zip_path contains Instagram following and follower JSON files."""
    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            names = zf.namelist()
            has_following = any(re.search(r'(?:^|/)following[^/]*\.json$', n) for n in names)
            has_followers = any(re.search(r'(?:^|/)followers_[^/]*\.json$', n) for n in names)
            return has_following and has_followers
    except (zipfile.BadZipFile, OSError):
        return False

def find_export_directory():
    """Find the Instagram export directory or .zip in the script folder or its parent (..)."""
    for export_path in EXPORT_PATHS:
        if os.path.isdir(export_path):
            return export_path

    parent_dir = os.path.dirname(SCRIPT_DIR)
    search_dirs = (SCRIPT_DIR, parent_dir)

    # Check for instagram-*.zip in script dir and its parent, newest first
    zip_candidates = []
    for search_dir in search_dirs:
        zip_candidates.extend(glob.glob(os.path.join(search_dir, 'instagram-*.zip')))
    zip_candidates.sort(key=os.path.getmtime, reverse=True)
    for zip_path in zip_candidates:
        if _zip_has_export_files(zip_path):
            return zip_path

    # Fallback: unzipped instagram-* folders in script dir or its parent
    for search_dir in search_dirs:
        for folder in sorted(glob.glob(os.path.join(search_dir, 'instagram-*')), key=os.path.getmtime, reverse=True):
            if not os.path.isdir(folder):
                continue
            for rel in ('connections/followers_and_following', 'followers_and_following'):
                candidate = os.path.join(folder, rel)
                if os.path.isdir(candidate):
                    return candidate

    return None

def username_from_string(value):
    """Extract a clean username from a value, href, or URL fragment."""
    if not value:
        return None

    s = str(value).strip()

    url_match = re.search(r'(?:https?://)?(?:www\.)?instagram\.com/(?:_u/)?([^/?#]+)', s, re.I)
    if url_match:
        s = url_match.group(1)

    if s.startswith('_u/'):
        s = s[3:]

    s = s.lstrip('@').rstrip('/')

    if not s or s in ('_u', 'www.instagram.com'):
        return None
    return s

def extract_username(entry):
    """Extract a username from a string_list_data entry."""
    for candidate in (entry.get('value'), entry.get('username'), entry.get('href')):
        username = username_from_string(candidate)
        if username:
            return username
    return None

def get_label_value(item, label):
    """Read a value from a label_values list by its label name."""
    for label_value in item.get('label_values', []) or []:
        if str(label_value.get('label', '')).lower() == label:
            return label_value.get('value')
    return None

def extract_user_entries(item):
    """
    Extract (username, timestamp) pairs from an export item.

    Entries appear either as `string_list_data` (followers/following) or as
    `label_values` with an item-level timestamp (pending follow requests).
    """
    entries = []

    for entry in item.get('string_list_data', []) or []:
        username = extract_username(entry)
        if username:
            entries.append((username, entry.get('timestamp') or item.get('timestamp') or 0))

    if not entries:
        username = (
            username_from_string(get_label_value(item, 'username'))
            or username_from_string(get_label_value(item, 'url'))
            or username_from_string(item.get('title'))
        )
        if username:
            entries.append((username, item.get('timestamp') or 0))

    return entries

def profile_url(username):
    """Build an Instagram profile URL using the /_u/ path."""
    return f"https://www.instagram.com/_u/{username}"

def get_relationship_list(data):
    """Return the list of relationship entries from old or new JSON formats."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in (
            'relationships_following',
            'relationships_followers',
            'relationships_follow_requests_sent',
        ):
            if isinstance(data.get(key), list):
                return data[key]
        for value in data.values():
            if isinstance(value, list):
                return value
    return []

def get_user_data_from_json(data):
    """Extract a dictionary of usernames and timestamps from parsed JSON data."""
    user_data = {}
    for item in get_relationship_list(data):
        for username, timestamp in extract_user_entries(item):
            user_data[username] = timestamp
    return user_data

def get_user_data_from_file(file_path):
    """
    Reads a JSON file and extracts a dictionary of usernames and timestamps.
    """
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            return get_user_data_from_json(json.load(f))
    except FileNotFoundError:
        print(f"Warning: File not found at {file_path}. Skipping.")
    except json.JSONDecodeError:
        print(f"Warning: Could not decode JSON from {file_path}. The file might be empty or corrupt.")
    except Exception as e:
        print(f"An unexpected error occurred with {file_path}: {e}")
    return {}

def load_export_data(source_path=None):
    """Load following_data dict and followers set from a directory or .zip file."""
    path = source_path or find_export_directory()
    if not path or not os.path.exists(path):
        raise FileNotFoundError(
            "Could not find Instagram export data. "
            "Place the instagram-*.zip in '..' (or this folder), or pass --export-dir."
        )

    following_data = {}
    followers = set()

    if os.path.isfile(path) and path.lower().endswith('.zip'):
        with zipfile.ZipFile(path, 'r') as zf:
            names = sorted(zf.namelist())
            following_files = [n for n in names if re.search(r'(?:^|/)following[^/]*\.json$', n)]
            follower_files = [n for n in names if re.search(r'(?:^|/)followers_[^/]*\.json$', n)]
            if not following_files:
                raise FileNotFoundError(f"No following*.json found in '{path}'.")
            if not follower_files:
                raise FileNotFoundError(f"No followers_*.json found in '{path}'.")
            for name in following_files:
                with zf.open(name) as f:
                    following_data.update(get_user_data_from_json(json.load(f)))
            for name in follower_files:
                with zf.open(name) as f:
                    followers.update(get_user_data_from_json(json.load(f)).keys())
        return path, following_data, followers

    if not os.path.isdir(path):
        raise FileNotFoundError(f"Export path is not a directory or .zip file: '{path}'.")

    following_files = sorted(glob.glob(os.path.join(path, 'following*.json')))
    follower_files = sorted(glob.glob(os.path.join(path, 'followers_*.json')))
    if not following_files:
        raise FileNotFoundError(f"No following*.json found in '{path}'.")
    if not follower_files:
        raise FileNotFoundError(f"No followers_*.json found in '{path}'.")

    for f in following_files:
        following_data.update(get_user_data_from_file(f))
    for f in follower_files:
        followers.update(get_user_data_from_file(f).keys())

    return path, following_data, followers

def main():
    """
    Main function to find users you follow who don't follow you back.
    """
    try:
        export_source, following_data, followers = load_export_data()
    except FileNotFoundError as e:
        print(f"Error: {e}")
        return

    print(f"Using export source: {export_source}")
    print(f"Found {len(following_data)} accounts you are following.")
    print(f"Found a total of {len(followers)} followers.")

    if following_data and followers:
        not_following_back_usernames = following_data.keys() - followers
        
        not_following_back_list = [
            (username, following_data[username]) 
            for username in not_following_back_usernames
        ]
        
        sorted_list = sorted(not_following_back_list, key=lambda item: item[1])

        print(f"\n--- {len(sorted_list)} Users Who Don't Follow You Back (sorted oldest to newest) ---")
        print(f"Skipping the first {skip_oldest_followers} users from being opened in tabs.")

        browser = None
        
        try:
            browser = webbrowser.get('chrome')
            list_for_tabs = sorted_list[skip_oldest_followers:]
            print(f"Will attempt to open the next {min(len(list_for_tabs), max_tabs_to_open)} profiles in Chrome...")
        except webbrowser.Error:
            print("Could not find Google Chrome. Printing all links to the console instead.")
        
        tabs_opened = 0
        for i, (username, timestamp) in enumerate(sorted_list):
            url = profile_url(username)

            if i < skip_oldest_followers:
                print(url)
            elif browser and tabs_opened < max_tabs_to_open:
                browser.open_new_tab(url)
                print(f"Opening tab ({tabs_opened + 1}/{max_tabs_to_open}): {url}")
                tabs_opened += 1
                time.sleep(0.1)
            else:
                print(url)
    else:
        print("\nCould not perform the comparison due to missing data.")


if __name__ == "__main__":
    main()
