import requests
from pathlib import Path

API_KEY = "pk.e2278b33278aa18b3e2f1a281b4e82b3"

# HSR Layout bounding box with some padding
bbox = {
    "BBOX": "77.62,12.89,77.67,12.93"  # minlon,minlat,maxlon,maxlat
}

url = "https://api.opencellid.org/cell/getInArea"
params = {
    "key": API_KEY,
    "BBOX": bbox["BBOX"],
    "format": "csv",
    "limit": 1000,
}

r = requests.get(url, params=params)
print("Status:", r.status_code)
print("Response preview:", r.text[:500])

Path("hsr_towers.csv").write_text(r.text)
print("Saved to hsr_towers.csv")