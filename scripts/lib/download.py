"""
NetCDF download utilities for WMS workers.
Downloads NetCDF files from remote HTTP/FTP sources.
"""

import datetime
import os
import tempfile
import urllib.request
import urllib.parse
from typing import List, Optional
from html.parser import HTMLParser


class DirectoryListParser(HTMLParser):
    """Parse Apache/Nginx directory listing to find files or folders."""
    
    def __init__(self, filter_extension=None, folders_only=False):
        super().__init__()
        self.items = []
        self.filter_extension = filter_extension
        self.folders_only = folders_only
        
    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            for attr, value in attrs:
                if attr == 'href':
                    # Skip parent directory
                    if value == '../':
                        continue
                    
                    # Skip absolute URLs (http://, https://, ftp://)
                    if value.startswith(('http://', 'https://', 'ftp://', '//')):
                        continue
                    
                    # Skip paths starting with / (absolute paths)
                    if value.startswith('/'):
                        continue
                    
                    if self.folders_only:
                        # Collect folders (end with /)
                        if value.endswith('/'):
                            # Extract just the folder name, not the full path
                            folder_name = value.rstrip('/').split('/')[-1]
                            if folder_name:  # Ignore empty strings
                                self.items.append(folder_name)
                    elif self.filter_extension:
                        # Filter by extension
                        if value.endswith(self.filter_extension):
                            # Extract just the filename
                            filename = value.split('/')[-1]
                            if filename:
                                self.items.append(filename)
                    else:
                        # Collect everything
                        item_name = value.rstrip('/').split('/')[-1]
                        if item_name:
                            self.items.append(item_name)


def _fetch_listing(url: str, attempts: int = 4) -> str:
    """
    GET a directory listing, retrying transient errors (timeouts, 5xx).
    A 404 is raised immediately (missing folder is normal, e.g. a skipped run);
    without retries a short JRC hiccup looked like "nothing new".
    """
    import time
    import urllib.error

    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            if e.code == 404 or attempt == attempts:
                raise
        except Exception:
            if attempt == attempts:
                raise
        time.sleep(10 * attempt)


def list_remote_nc_files(base_url: str) -> List[str]:
    """
    List all .nc files from a remote directory.
    
    Args:
        base_url: URL to directory (e.g., https://example.com/data/)
        
    Returns:
        List of .nc filenames
    """
    try:
        html = _fetch_listing(base_url)

        parser = DirectoryListParser(filter_extension='.nc')
        parser.feed(html)
        
        return parser.items
    except Exception as e:
        print(f"Warning: Could not list files from {base_url}: {e}")
        return []


def list_remote_folders(url: str) -> List[str]:
    """
    List all subdirectories from a remote directory.
    
    Args:
        url: URL to directory (e.g., https://example.com/2026/)
        
    Returns:
        List of folder names (without trailing /)
    """
    try:
        html = _fetch_listing(url)

        parser = DirectoryListParser(folders_only=True)
        parser.feed(html)

        return parser.items
    except Exception as e:
        # 404 (folder not published yet) or persistent error - return empty list
        if not (hasattr(e, "code") and e.code == 404):
            print(f"Warning: Could not list folders from {url}: {e}")
        return []


def iterate_files_in_periods(
    base_url: str,
    periods: List[tuple],
    hours: List[str] = None,
    use_tracking: bool = True,
    since_date=None
):
    """
    Automatically discover and iterate .nc files in specified (year, month) periods.
    
    Prehľadáva iba zadané (rok, mesiac) kombinácie – nie celý rok.
    
    Args:
        base_url: Base URL (e.g., ".../medium_term_forecasts/")
        periods: List of (year, month) tuples (e.g., [(2026, 3)])
        hours: Hour folders to check (default: ["00", "12"])
        use_tracking: Check PostgreSQL tracking (default: True)
        since_date: Optional datetime.date; day folders older than this are skipped
    
    Yields:
        (filename, full_url, metadata) for unprocessed files only
    """
    if hours is None:
        hours = ["00", "12"]
    
    # Import tracking if enabled
    if use_tracking:
        try:
            from . import tracking
        except ImportError:
            use_tracking = False
            print("⚠️  Tracking not available")
    
    # Ensure base_url ends with /
    if not base_url.endswith('/'):
        base_url += '/'
    
    print(f"\n🔍 AUTO-DISCOVERING FILES")
    print(f"   Base URL: {base_url}")
    print(f"   Periods: {[f'{y}/{m:02d}' for y, m in periods]}")
    print(f"   Hours: {hours}\n")
    
    # ✅ OPTIMIZATION: Load all processed files ONCE (batch query)
    processed_files = set()
    if use_tracking:
        try:
            print(f"📊 Loading processed files from PostgreSQL...")
            # Get all successfully processed filenames
            with tracking.get_db_cursor() as cur:
                cur.execute("""
                    SELECT filename FROM wms_processing_log
                    WHERE status IN ('success', 'skipped')
                """)
                processed_files = {row[0] for row in cur.fetchall()}
                print(f"   ✅ Loaded {len(processed_files)} processed file(s)\n")
        except Exception as e:
            print(f"   ⚠️  Tracking load failed: {e}\n")
    
    total_files = 0
    skipped_files = 0
    
    for year, month in periods:
        month_str = f"{month:02d}"
        year_url = f"{base_url}{year}/"
        month_url = f"{year_url}{month_str}/"
        print(f"\n📅 Processing period: {year}/{month_str}")
        
        # Discover all day folders in the specific month
        days = list_remote_folders(month_url)
        if not days:
            print(f"   ⚠️  No day folders found in {year}/{month_str}")
            continue
        
        print(f"   ✅ Found {len(days)} day(s)")
        
        for day in sorted(days):
            if since_date is not None:
                try:
                    if datetime.date(year, month, int(day)) < since_date:
                        continue
                except ValueError:
                    pass  # non-numeric folder name: don't filter
            day_url = f"{month_url}{day}/"
            
            for hour in hours:
                hour_url = f"{day_url}{hour}/"
                
                # List .nc files in this hour folder
                nc_files = list_remote_nc_files(hour_url)
                
                if not nc_files:
                    continue
                
                for nc_file in nc_files:
                    total_files += 1
                    
                    # ✅ FAST: In-memory lookup instead of database query
                    if use_tracking and nc_file in processed_files:
                        skipped_files += 1
                        continue  # Skip already processed
                    
                    # Build file URL and metadata
                    file_url = urllib.parse.urljoin(hour_url, nc_file)
                    
                    try:
                        timestamp = parse_timestamp_from_filename(nc_file)
                    except:
                        timestamp = "unknown"
                    
                    metadata = {
                        "year": year,
                        "month": month_str,
                        "day": day,
                        "hour": hour,
                        "timestamp": timestamp,
                        "source_url": hour_url
                    }
                    
                    # Yield unprocessed file
                    print(f"      📄 {year}/{month_str}/{day}/{hour}: {nc_file}")
                    yield (nc_file, file_url, metadata)
    
    print(f"\n📊 DISCOVERY SUMMARY")
    print(f"   Total files discovered: {total_files}")
    if use_tracking:
        print(f"   Already processed (skipped): {skipped_files}")
        print(f"   To download: {total_files - skipped_files}")



DOWNLOAD_WORKERS = int(os.environ.get("DOWNLOAD_WORKERS", "16"))
_SEG_SIZE = 64 * 1024 * 1024   # 64 MiB byte-range segments
_CHUNK = 1024 * 1024


def _remote_size(url: str) -> tuple[int, bool]:
    """Return (Content-Length, supports_byte_ranges) via HEAD, with retries."""
    import time
    import requests

    last = None
    for attempt in range(5):
        try:
            # Preferred: 1-byte range GET -> "Content-Range: bytes 0-0/<size>".
            # (JRC's HEAD responses are sometimes very slow / time out.)
            with requests.get(url, headers={"Range": "bytes=0-0"}, stream=True,
                              timeout=(30, 60), allow_redirects=True) as r:
                cr = r.headers.get("Content-Range", "")
                if r.status_code == 206 and "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                    return int(cr.rsplit("/", 1)[1]), True
                if r.status_code == 200 and "Content-Length" in r.headers:
                    return int(r.headers["Content-Length"]), False
            r = requests.head(url, timeout=30, allow_redirects=True)
            if r.status_code == 200 and "Content-Length" in r.headers:
                ranges = r.headers.get("Accept-Ranges", "").lower() == "bytes"
                return int(r.headers["Content-Length"]), ranges
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = e
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"cannot get size of {url}: {last}")


def _download_single_stream(url: str, local_path: str, size: int) -> None:
    import requests

    with requests.get(url, stream=True, timeout=(30, 120)) as r:
        r.raise_for_status()
        with open(local_path, "wb") as f:
            for chunk in r.iter_content(_CHUNK):
                if chunk:
                    f.write(chunk)


def _download_segmented(url: str, local_path: str, size: int, workers: int) -> None:
    """Parallel byte-range download (much faster than one stream from JRC)."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    import requests

    with open(local_path, "wb") as f:
        f.truncate(size)

    segs = [(s, min(s + _SEG_SIZE, size) - 1) for s in range(0, size, _SEG_SIZE)]
    lock = threading.Lock()
    stats = {"bytes": 0, "done": 0}
    t0 = time.time()

    def fetch(seg):
        start, end = seg
        last = None
        for attempt in range(1, 21):
            try:
                with requests.get(url, headers={"Range": f"bytes={start}-{end}"},
                                  stream=True, timeout=(30, 60)) as r:
                    if r.status_code != 206:
                        raise RuntimeError(f"HTTP {r.status_code}")
                    pos = start
                    fd = os.open(local_path, os.O_WRONLY)
                    try:
                        for chunk in r.iter_content(_CHUNK):
                            if chunk:
                                os.pwrite(fd, chunk, pos)
                                pos += len(chunk)
                    finally:
                        os.close(fd)
                if pos != end + 1:
                    raise RuntimeError(f"short segment {pos - start}/{end + 1 - start}")
                with lock:
                    stats["bytes"] += end + 1 - start
                    stats["done"] += 1
                    if stats["done"] % 20 == 0 or stats["done"] == len(segs):
                        mib = stats["bytes"] / 1048576
                        print(f"   📥 {stats['done']}/{len(segs)} segments, "
                              f"{mib:,.0f} MiB, {mib / max(time.time() - t0, 1):.1f} MiB/s", flush=True)
                return
            except Exception as e:  # retry the whole segment
                last = e
                time.sleep(min(30, 2 * attempt))
        raise RuntimeError(f"segment {start}-{end} failed: {last}")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(fetch, segs))   # re-raises the first segment failure


def download_nc_file(url: str, local_path: str) -> bool:
    """
    Download a NetCDF file from URL to local path.

    Uses parallel HTTP byte-range requests (DOWNLOAD_WORKERS threads, default 16)
    when the server supports them, else a single stream. The final size is
    verified against Content-Length, so a truncated download is reported as a
    failure instead of being handed to the workers (-> HDF errors).

    Returns:
        True if successful, False otherwise
    """
    filename = os.path.basename(local_path)
    try:
        import time

        size, ranges = _remote_size(url)
        mode = f"{DOWNLOAD_WORKERS} parallel segments" if ranges and DOWNLOAD_WORKERS > 1 else "single stream"
        print(f"📥 {filename}: {size / 1073741824:.1f} GiB, {mode}", flush=True)
        t0 = time.time()

        if ranges and DOWNLOAD_WORKERS > 1:
            _download_segmented(url, local_path, size, DOWNLOAD_WORKERS)
        else:
            _download_single_stream(url, local_path, size)

        got = os.path.getsize(local_path)
        if got != size:
            raise RuntimeError(f"size mismatch: got {got}, expected {size}")

        print(f"✅ {filename} ({size / 1048576 / max(time.time() - t0, 1):.1f} MiB/s)", flush=True)
        return True

    except Exception as e:
        print(f"  ✗ Download failed: {e}")
        if os.path.exists(local_path):
            os.remove(local_path)
        return False


def download_from_url_pattern(
    base_url: str,
    temp_dir: str,
    subfolders: Optional[List[str]] = None,
    use_tracking: bool = True
) -> List[str]:
    """
    Download all .nc files from a URL and its subfolders.
    Skips files that have already been successfully processed (if tracking enabled).
    
    Args:
        base_url: Base URL (e.g., https://example.com/data/2026/01/01/)
        temp_dir: Local temporary directory to download to
        subfolders: List of subfolder names to check (e.g., ['00', '12'])
        use_tracking: If True, skip already-processed files
        
    Returns:
        List of downloaded file paths
    """
    downloaded_files = []
    
    # Import tracking here to avoid circular dependency
    if use_tracking:
        try:
            from . import tracking
        except ImportError:
            use_tracking = False
            print("⚠️  Tracking not available, downloading all files")
    
    # Ensure base_url ends with /
    if not base_url.endswith('/'):
        base_url += '/'
    
    # Collect all files to potentially download
    files_to_check = []
    
    # If subfolders specified, iterate through them
    if subfolders:
        for subfolder in subfolders:
            subfolder_url = urllib.parse.urljoin(base_url, subfolder + '/')
            print(f"\nChecking subfolder: {subfolder_url}")
            
            # List files in subfolder
            nc_files = list_remote_nc_files(subfolder_url)
            
            if not nc_files:
                print(f"  No .nc files found in {subfolder}/")
                continue
            
            print(f"  Found {len(nc_files)} .nc file(s)")
            
            # Add to check list with full URL
            for nc_file in nc_files:
                file_url = urllib.parse.urljoin(subfolder_url, nc_file)
                files_to_check.append((nc_file, file_url))
    else:
        # No subfolders, download directly from base_url
        print(f"\nChecking: {base_url}")
        nc_files = list_remote_nc_files(base_url)
        
        if not nc_files:
            print("  No .nc files found")
            return []
        
        print(f"  Found {len(nc_files)} .nc file(s)")
        
        for nc_file in nc_files:
            file_url = urllib.parse.urljoin(base_url, nc_file)
            files_to_check.append((nc_file, file_url))
    
    # Filter out already-processed files if tracking enabled
    if use_tracking and files_to_check:
        print(f"\n📊 Checking processing status...")
        
        # Extract timestamps and check tracking
        files_with_timestamps = []
        for nc_file, file_url in files_to_check:
            try:
                # Try to extract timestamp from filename
                timestamp = parse_timestamp_from_filename(nc_file)
                
                if tracking.is_file_processed(nc_file, timestamp):
                    print(f"  ⏭️  Skip (already processed): {nc_file}")
                    continue
                    
                files_with_timestamps.append((nc_file, file_url, timestamp))
                
            except Exception:
                # If can't extract timestamp, download anyway
                files_with_timestamps.append((nc_file, file_url, "unknown"))
        
        if not files_with_timestamps:
            print(f"\n✅ All files already processed! Nothing to download.")
            return []
        
        print(f"\n📥 Downloading {len(files_with_timestamps)} new/unprocessed file(s)...")
    else:
        files_with_timestamps = [(f[0], f[1], "unknown") for f in files_to_check]
    
    # Download files
    for nc_file, file_url, timestamp in files_with_timestamps:
        local_path = os.path.join(temp_dir, nc_file)
        
        if download_nc_file(file_url, local_path):
            downloaded_files.append(local_path)
            
            # Mark as downloading in tracking
            if use_tracking and timestamp != "unknown":
                try:
                    tracking.mark_file_downloading(nc_file, timestamp, file_url, None)
                except Exception as e:
                    print(f"  ⚠️  Tracking update failed: {e}")
    
    return downloaded_files


def parse_timestamp_from_filename(filename: str) -> str:
    """
    Extract YYYYMMDDHHMM timestamp from NetCDF filename.
    
    Args:
        filename: NetCDF filename
        
    Returns:
        12-digit timestamp string
        
    Raises:
        ValueError: If timestamp cannot be extracted
    """
    import re
    
    # Try pattern: _YYYYMMDDHHMM-
    m = re.search(r"_(\d{12})-", filename)
    if m:
        return m.group(1)
    
    # Try pattern: _YYYYMMDDHHMM.
    m = re.search(r"_(\d{12})\.", filename)
    if m:
        return m.group(1)
    
    # Try any 12 consecutive digits
    m = re.search(r"(\d{12})", filename)
    if m:
        return m.group(1)
    
    raise ValueError(f"Cannot extract timestamp from filename: {filename}")




