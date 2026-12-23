"""
Disk scan service for filesystem-based duplicate detection.
Scans directories directly, by what the names of the files say.
"""

import logging
import os
import re
from pathlib import Path
from typing import Dict, List, Optional

from typing_extensions import TypedDict

from app.services.media_server.file_probe import (
    is_sample_file,
    is_video_file,
    probe_file,
)

logger = logging.getLogger(__name__)


DEFAULT_QUALITY_MARKERS = [
    # Resolution markers
    r"\b1080p\b",
    r"\b720p\b",
    r"\b2160p\b",
    r"\b4k\b",
    r"\buhd\b",
    r"\b480p\b",
    r"\b576p\b",
    r"\b540p\b",
    r"\b360p\b",
    # Source markers
    r"\bbluray\b",
    r"\bblu-ray\b",
    r"\bbrrip\b",
    r"\bbdrip\b",
    r"\bweb-dl\b",
    r"\bwebdl\b",
    r"\bwebrip\b",
    r"\bweb\b",
    r"\bhdtv\b",
    r"\bdvd\b",
    r"\bdvdrip\b",
    r"\bremux\b",
    r"\bhdcam\b",
    r"\bcam\b",
    r"\btelesync\b",
    r"\bts\b",
    r"\bworkprint\b",
    r"\bwp\b",
    r"\bpdtv\b",
    r"\bsdtv\b",
    # Codec markers
    r"\bx264\b",
    r"\bx265\b",
    r"\bh\.?264\b",
    r"\bh\.?265\b",
    r"\bhevc\b",
    r"\bavc\b",
    r"\bvc-?1\b",
    r"\bmpeg-?2\b",
    r"\bav1\b",
    # Bit depth
    r"\b10bit\b",
    r"\b8bit\b",
    r"\b12bit\b",
    # Audio markers
    r"\bdts\b",
    r"\bdts-hd\b",
    r"\bdts-x\b",
    r"\bhd\b",
    r"\batmos\b",
    r"\btruehd\b",
    r"\bma\b",
    r"\baac\b",
    r"\bac3\b",
    r"\bdd\b",
    r"\bdd\+\b",
    r"\beac3\b",
    r"\bflac\b",
    r"\blpcm\b",
    r"\bmp3\b",
    r"\bopus\b",
    r"\bvorbis\b",
    # Audio channels
    r"\b5\.1\b",
    r"\b7\.1\b",
    r"\b2\.0\b",
    r"\b1\.0\b",
    r"\bmono\b",
    r"\bstereo\b",
    r"\bsurround\b",
    # HDR formats
    r"\bhdr\b",
    r"\bhdr10\b",
    r"\bhdr10\+\b",
    r"\bdolby[\s\.]?vision\b",
    r"\bdv\b",
    r"\bsdr\b",
    # Language markers
    r"\bnordic\b",
    r"\bswedish\b",
    r"\benglish\b",
    r"\beng\b",
    r"\bmulti\b",
    r"\bdual[\s\.]?audio\b",
    r"\bfrench\b",
    r"\bgerman\b",
    r"\bspanish\b",
    r"\bitalian\b",
    r"\bjapanese\b",
    r"\bchinese\b",
    # Edition markers
    r"\bextended\b",
    r"\bunrated\b",
    r"\bdirector'?s?[\s\.]?cut\b",
    r"\btheatrical\b",
    r"\bultimate\b",
    r"\bremastered\b",
    r"\bimax\b",
    r"\bcriterion\b",
    r"\bspecial[\s\.]?edition\b",
    # Version markers
    r"\bproper\b",
    r"\brepack\b",
    r"\brerip\b",
    r"\breal\b",
    # Container/format
    r"\bmkv\b",
    r"\bmp4\b",
    r"\bavi\b",
    r"\bm4v\b",
    r"\bts\b",
]


class DiskFileInfo(TypedDict):
    """Information about a file found on disk"""

    path: str
    size: int
    is_hardlink: bool
    inode: int


class DiskScanService:
    """Finds files of the same movie or episode in folders, by their names."""

    def __init__(self, size_threshold_percent: Optional[float] = None):
        """
        Args:
            size_threshold_percent: Only group a file with others when its size
                differs by no more than this from one of them, e.g. 5.0
        """
        self.size_threshold_percent = size_threshold_percent

    def find_duplicate_movies_on_disk(
        self, directory_paths: List[str]
    ) -> Dict[str, List[DiskFileInfo]]:
        """Files of the same movie under these directories, by its name and year"""
        return self._find_duplicates(directory_paths, is_movie=True)

    def find_duplicate_episodes_on_disk(
        self, directory_paths: List[str]
    ) -> Dict[str, List[DiskFileInfo]]:
        """Files of the same episode under these directories, by show and episode"""
        return self._find_duplicates(directory_paths, is_movie=False)

    def _find_duplicates(
        self, directory_paths: List[str], is_movie: bool
    ) -> Dict[str, List[DiskFileInfo]]:
        files = self._scan_all_directories(directory_paths)
        groups = self._group_by_normalized_name(files, is_movie)
        if self.size_threshold_percent is not None:
            groups = self._split_by_size(groups)
        duplicates = self._process_groups(groups)
        logger.info(
            f"Found {len(files)} video files and {len(duplicates)} duplicate groups "
            f"in {len(directory_paths)} directories"
        )
        return duplicates

    def _scan_all_directories(self, directory_paths: List[str]) -> List[str]:
        """
        Scan all directories for video files.

        Args:
            directory_paths: List of directories to scan

        Returns:
            Combined list of all video file paths
        """
        all_files: List[str] = []

        for directory in directory_paths:
            if not os.path.exists(directory):
                logger.warning(f"Directory does not exist: {directory}")
                continue

            all_files.extend(self._scan_directory(directory))

        return all_files

    def _scan_directory(self, directory: str) -> List[str]:
        """
        Scan a directory and its subdirectories for video files, without samples.

        Args:
            directory: Directory path to scan

        Returns:
            List of video file paths
        """
        video_files: List[str] = []

        for root, _, files in os.walk(directory):
            for file in files:
                file_path = os.path.join(root, file)
                if not is_video_file(file_path) or is_sample_file(file_path):
                    continue
                if probe_file(file_path).exists:
                    video_files.append(file_path)
                else:
                    logger.warning(f"Could not read {file_path}")

        return video_files

    def _normalize_articles(self, name: str) -> str:
        """
        Move leading articles (The, A, An) to the end for better matching.

        Based on Radarr's CleanTitle implementation:
        - "The Movie" -> "Movie, The"
        - "A Film" -> "Film, A"
        - "An Episode" -> "Episode, An"

        Args:
            name: Name to normalize

        Returns:
            Name with articles moved to end
        """
        name = name.strip()

        # Pattern to match leading articles with word boundary
        article_pattern = r"^(the|a|an)\s+"
        match = re.match(article_pattern, name, re.IGNORECASE)

        if match:
            article = match.group(1)
            rest = name[len(match.group(0)) :]
            # Move article to end with comma (lowercase for consistency)
            return f"{rest}, {article.lower()}"

        return name

    def _parse_with_fallback(
        self, file_path: str, is_movie: bool = True
    ) -> Optional[str]:
        """
        Parse filename with 3-level fallback chain (inspired by Radarr/Sonarr).

        Fallback levels:
        1. Filename only: "Movie.2020.1080p.BluRay.mkv"
        2. Directory + Filename: "Movies/Movie (2020)/Movie.2020.1080p.BluRay.mkv"
        3. Directory + Extension: "Movies/Movie (2020)/.mkv" (last resort for badly named files)

        Args:
            file_path: Full path to file
            is_movie: True for movies, False for episodes

        Returns:
            Normalized identifier for grouping, or None if unparseable
        """
        filename = os.path.basename(file_path)
        parent_dir = os.path.basename(os.path.dirname(file_path))

        # Level 1: Try filename only
        if is_movie:
            normalized = self._normalize_filename(filename)
            year = self._extract_year(filename)

            # Check if we got meaningful content (not just extension or empty)
            if normalized and len(normalized) > 2:
                key = f"{normalized}|{year}" if year else normalized
                return key

            # Level 2: Try directory + filename
            combined = f"{parent_dir} {filename}"
            normalized = self._normalize_filename(combined)
            year = self._extract_year(combined)

            if normalized and len(normalized) > 2:
                key = f"{normalized}|{year}" if year else normalized
                return key

            # Level 3: Try directory + extension (last resort)
            ext = os.path.splitext(filename)[1]
            combined = f"{parent_dir}{ext}"
            normalized = self._normalize_filename(combined)
            year = self._extract_year(parent_dir)

            if normalized and len(normalized) > 2:
                key = f"{normalized}|{year}" if year else normalized
                return key
        else:
            # Every show has an S01E01: the key holds the show's folder too
            show_dir = os.path.dirname(file_path)
            if re.fullmatch(r"(?i)season[\s._-]*\d+|specials", parent_dir):
                show_dir = os.path.dirname(show_dir)
            show = os.path.basename(show_dir).lower()

            # For episodes, try filename first
            episode_info = self._extract_episode_info(filename)

            if episode_info:
                return f"{show}|{episode_info}"

            # Level 2: Try directory + filename for episodes
            combined = f"{parent_dir} {filename}"
            episode_info = self._extract_episode_info(combined)

            if episode_info:
                return f"{show}|{episode_info}"

            # Level 3: Try directory name only
            episode_info = self._extract_episode_info(parent_dir)

            if episode_info:
                return f"{show}|{episode_info}"

        return None

    def _normalize_filename(self, filename: str) -> str:
        """
        Normalize a filename for comparison.

        Removes quality markers, special characters, etc.

        Args:
            filename: Filename to normalize

        Returns:
            Normalized filename
        """
        name = Path(filename).stem
        name = name.lower()

        for pattern in DEFAULT_QUALITY_MARKERS:
            name = re.sub(pattern, "", name, flags=re.IGNORECASE)

        # Replace separators with spaces
        name = re.sub(r"[\.\-_]+", " ", name)

        # Normalize whitespace
        name = re.sub(r"\s+", " ", name).strip()

        # Normalize articles (The, A, An) - do this AFTER cleaning
        name = self._normalize_articles(name)

        return name

    def _extract_year(self, filename: str) -> Optional[str]:
        """
        Extract year from filename.

        Args:
            filename: Filename to extract year from

        Returns:
            Year as string, or None if not found
        """
        match = re.search(r"\b(19\d{2}|20\d{2})\b", filename)
        return match.group(1) if match else None

    def _extract_episode_info(self, filename: str) -> Optional[str]:
        """
        Extract episode information from filename (S01E01 format).

        Args:
            filename: Filename to extract episode info from

        Returns:
            Episode info in S00E00 format, or None if not found
        """
        patterns = [
            r"[sS](\d{1,2})[eE](\d{1,2})",
            r"(\d{1,2})x(\d{1,2})",
            r"[sS]eason[\s\.]?(\d{1,2})[\s\.]?[eE]pisode[\s\.]?(\d{1,2})",
        ]

        for pattern in patterns:
            match = re.search(pattern, filename)
            if match:
                season = int(match.group(1))
                episode = int(match.group(2))
                return f"S{season:02d}E{episode:02d}"

        return None

    def _are_sizes_similar(self, size1: int, size2: int) -> bool:
        if size1 == size2:
            return True
        difference_percent = abs(size1 - size2) / max(size1, size2) * 100
        return difference_percent <= self.size_threshold_percent

    def _split_by_size(self, groups: Dict[str, List[str]]) -> Dict[str, List[str]]:
        """Split each group, so that every size is similar to another in its part"""
        result: Dict[str, List[str]] = {}

        for name_key, file_paths in groups.items():
            size_groups: Dict[str, Dict[str, int]] = {}

            for file_path in file_paths:
                probe = probe_file(file_path)
                if not probe.exists:
                    continue
                for sizes in size_groups.values():
                    if any(
                        self._are_sizes_similar(probe.size, size)
                        for size in sizes.values()
                    ):
                        sizes[file_path] = probe.size
                        break
                else:
                    group_key = f"{name_key}|~{probe.size // (1024 * 1024)}MB"
                    size_groups[group_key] = {file_path: probe.size}

            result.update(
                {
                    key: list(sizes)
                    for key, sizes in size_groups.items()
                    if len(sizes) > 1
                }
            )

        return result

    def _group_by_normalized_name(
        self, files: List[str], is_movie: bool = True
    ) -> Dict[str, List[str]]:
        """
        Group files by normalized name using 3-level fallback parsing.

        Args:
            files: List of file paths
            is_movie: True for movies, False for episodes

        Returns:
            Dict mapping normalized name to list of file paths
        """
        groups: Dict[str, List[str]] = {}

        for file_path in files:
            # Use fallback parsing chain (filename -> dir+file -> dir+ext)
            key = self._parse_with_fallback(file_path, is_movie)

            if not key:
                logger.debug(
                    f"Could not parse file with fallback: {file_path}, skipping"
                )
                continue

            if key not in groups:
                groups[key] = []
            groups[key].append(file_path)

        # Only keep groups with potential duplicates
        duplicate_groups = {k: v for k, v in groups.items() if len(v) > 1}

        logger.debug(
            f"Grouped {len(files)} files into {len(duplicate_groups)} potential duplicate groups"
        )

        return duplicate_groups

    def _process_groups(
        self, groups: Dict[str, List[str]]
    ) -> Dict[str, List[DiskFileInfo]]:
        """
        Describe the files of each group, leaving out further links to one of them.

        Args:
            groups: Dict mapping key to list of file paths

        Returns:
            Dict mapping key to list of DiskFileInfo objects, for the groups
            that still have several files
        """
        result: Dict[str, List[DiskFileInfo]] = {}

        for key, file_paths in groups.items():
            by_inode: Dict[int, DiskFileInfo] = {}

            for file_path in file_paths:
                probe = probe_file(file_path)
                if probe.inode is None:
                    logger.warning(f"Could not read {file_path}")
                    continue
                info: DiskFileInfo = {
                    "path": file_path,
                    "size": probe.size,
                    "is_hardlink": probe.is_hardlink,
                    "inode": probe.inode,
                }
                by_inode.setdefault(probe.inode, info)

            if len(by_inode) > 1:
                result[key] = list(by_inode.values())

        return result
