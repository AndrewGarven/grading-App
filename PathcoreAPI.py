import requests
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import re
from pathlib import Path
import time
from urllib.parse import urljoin, urlparse, quote
import webbrowser

class PathcoreAPI:

    '''
    Simple python implimentation of the pathcore API for pulling pathology images from pathcore. 

    inputs:

        - pathcore_auth_json (str): file path to a auth_json file (json) containing pathcore credentials.

            this json file should be structured like this:

            {
                "email": "YOUR_EMAIL",
                "password": "YOUR_PASSWORD"
            }

        - connection_time (int): number of hours you require an API token

        - pathcore_URL (str): pathcore URL containing your whole slide images (ex. 'https://queensu.pathcore.com/')

    '''

    def __init__(self,
                 auth_json,
                 connection_time,
                 pathcore_url = 'https://queensu.pathcore.com'):
        
        self.auth_json = auth_json
        self.connection_time = connection_time
        self.pathcore_url = pathcore_url

        conn_time_seconds = int(round(connection_time * 3600))

        self.session = requests.Session()

        with open(self.auth_json, 'r') as file:
            credentials = json.load(file)

        response = self.session.post(
            f"{self.pathcore_url}/api/token",
            params={"expires_in": conn_time_seconds},
            json = credentials,
            timeout = 30
        )

        response.raise_for_status()

        authentication = response.json()

        # Generate and store API token
        self.token = authentication['token']

        self.session.headers.update({
            "Authorization": f"Bearer {self.token}"
        })

        # Generate time until API token expires
        token_expiry = authentication['expires']
        expiration = datetime.fromisoformat(
            token_expiry
        ).replace(tzinfo=timezone.utc)
        expiration_eastern = expiration.astimezone(
            ZoneInfo("America/Toronto")
        )
        remaining_seconds = max(
            0,
            (expiration - datetime.now(timezone.utc)).total_seconds()
        )

        remaining_hours = remaining_seconds / 3600

        print(f"You are now connected to Pathcore. You have {remaining_hours} hours to download these images.")
        print(f"Your token expires at {expiration_eastern.strftime('%I:%M %p %Z')}.")


    def get_image_ids(self, image_names, folder_id=None):
        """Find Pathcore image IDs using their filenames."""
    
        if isinstance(image_names, str):
            image_names = [image_names]
    
        # Retrieve all pages from an API endpoint
        def get_all_items(endpoint):
        
            items = []
            page = 1
    
            while True:
                response = self.session.get(
                    f"{self.pathcore_url}/api/{endpoint}",
                    params={"per_page": 100, "page": page},
                    timeout=30
                )
                response.raise_for_status()
    
                data = response.json()
                items.extend(data["items"])
    
                if not data.get("next_page"):
                    break
                
                page = data["next_page"]
    
            return items
    
        # Identify folders to search
        if folder_id is None:
            folders = get_all_items("folder")
            folder_ids = [folder["id"] for folder in folders]
        else:
            folder_ids = [folder_id]
    
        # Create a dictionary to store matching IDs
        matches = {name: [] for name in image_names}
    
        # Search folder contents
        for current_folder in folder_ids:
        
            images = get_all_items(f"folder/{current_folder}/children")
    
            for image in images:
            
                if image.get("node_type") != "image":
                    continue
                
                name = image.get("display_name")
    
                if name in matches:
                    matches[name].append(image["id"])
    
        # Verify each filename has exactly one match
        image_ids = {}
    
        for name in image_names:
        
            if len(matches[name]) == 0:
                raise ValueError(f"Image not found: {name}")
    
            if len(matches[name]) > 1:
                raise ValueError(f"Multiple images found: {name}")
    
            image_ids[name] = matches[name][0]
    
        return image_ids
    
    
    def get_image_id(self, image_name, folder_id=None):
        """Find the Pathcore image ID for a single filename."""
    
        image_ids = self.get_image_ids([image_name], folder_id)
    
        return image_ids[image_name]
        


    def pull_image(self, image_names, output_path=None):
        """Download complete Pathcore images using their filenames."""
    
        # 1. Prepare inputs and output directory
        if isinstance(image_names, str):
            image_names = [image_names]
    
        output_dir = Path(output_path) if output_path else Path.cwd() / "Pathcore_Downloads"
        output_dir.mkdir(parents=True, exist_ok=True)
    
        downloaded_files = []
    
        # Retrieve all image IDs in one repository search
        image_ids = self.get_image_ids(image_names)
    
        # 2. Process each requested image
        for image_name in image_names:
        
            image_id = image_ids[image_name]
    
            print(f"\nProcessing: {image_name}")
    
            # Define output filename
            image_stem = Path(image_name).stem
    
            image_stem = re.sub(
                r'[<>:"/\\|?*\x00-\x1f]',
                "_",
                image_stem
            )
    
            output_file = output_dir / f"{image_stem}.tar"
    
            # Skip previously downloaded images
            if output_file.exists():
                print(f"Already downloaded: {output_file.name}")
                downloaded_files.append(output_file)
                continue
            
            # 3. Retrieve image metadata
            response = self.session.get(
                f"{self.pathcore_url}/api/image/{image_id}",
                timeout=30
            )
            response.raise_for_status()
    
            node_id = response.json()["node_id"]
    
            # 4. Request archive generation
            response = self.session.get(
                f"{self.pathcore_url}/api/tree_node/download",
                params={
                    "ids": node_id,
                    "format": "tar",
                    "mode": "save"
                },
                allow_redirects=False,
                timeout=30
            )
            response.raise_for_status()
    
            if response.status_code != 302:
                raise RuntimeError("Pathcore did not return the expected redirect.")
    
            task_url = urljoin(
                self.pathcore_url,
                response.headers["Location"]
            )
    
            if (
                urlparse(task_url).scheme,
                urlparse(task_url).netloc
            ) != (
                urlparse(self.pathcore_url).scheme,
                urlparse(self.pathcore_url).netloc
            ):
                raise RuntimeError("Unexpected archive task URL.")
    
            # 5. Wait for archive generation
            print("Waiting for archive generation...")
    
            deadline = time.monotonic() + 1800
    
            while time.monotonic() < deadline:
            
                response = self.session.get(task_url, timeout=30)
                response.raise_for_status()
    
                task = response.json()
                state = task["state"]
    
                if state == "SUCCESS":
                    download_token = task.get("info")
    
                    if not download_token:
                        raise RuntimeError("Archive generation returned no download token.")
    
                    break
                
                if state in ("FAILURE", "REVOKED"):
                    raise RuntimeError(f"Archive generation failed: {task.get('info')}")
    
                time.sleep(5)
    
            else:
                raise TimeoutError("Archive generation timed out.")
    
            print("Archive successfully generated!")
    
            # 6. Download the archive
            download_url = (
                f"{self.pathcore_url}/api/temp_download/"
                f"{quote(download_token, safe='')}"
            )
    
            temporary_file = output_file.with_suffix(".tar.part")
    
            if temporary_file.exists():
                raise FileExistsError(f"Incomplete download already exists: {temporary_file}")
    
            try:
                with self.session.get(
                    download_url,
                    stream=True,
                    timeout=(30, 300)
                ) as response:
    
                    response.raise_for_status()
    
                    expected_size = response.headers.get("Content-Length")
                    total_downloaded = 0
    
                    with temporary_file.open("xb") as file:
                    
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                        
                            if chunk:
                                file.write(chunk)
                                total_downloaded += len(chunk)
    
                    # Verify the download size
                    if expected_size is not None:
                        if total_downloaded != int(expected_size):
                            raise IOError("Incomplete archive download.")
    
                # Rename only after a successful download
                temporary_file.rename(output_file)
    
            except Exception:
                temporary_file.unlink(missing_ok=True)
                raise
            
            print(f"Downloaded: {output_file.name}")
            print(f"Size: {total_downloaded / 1e9:.2f} GB")
    
            downloaded_files.append(output_file)

            return downloaded_files

    def view_image(self, image_name, folder_id):
        """Open an image in the Pathcore viewer."""

        image_id = self.get_image_id(image_name, folder_id=folder_id)

        viewer_url = f"{self.pathcore_url}/view/{image_id}"

        webbrowser.open_new_tab(viewer_url)

        return viewer_url