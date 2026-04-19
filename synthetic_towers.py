import random
from pathlib import Path

# Bangalore bounding box
BBOX = {
    "min_lon": 77.45,
    "min_lat": 12.85,
    "max_lon": 77.75,
    "max_lat": 13.05
}

# Coverage classes and their radii
COVERAGE_CLASSES = [
    {"class": "4G", "radius": 400},
    {"class": "3G", "radius": 250},
    {"class": "2G", "radius": 150}
]

# Number of synthetic towers to generate
NUM_TOWERS = 1000

# Generate synthetic towers
def generate_towers():
    towers = []
    for _ in range(NUM_TOWERS):
        lon = random.uniform(BBOX["min_lon"], BBOX["max_lon"])
        lat = random.uniform(BBOX["min_lat"], BBOX["max_lat"])
        coverage = random.choice(COVERAGE_CLASSES)
        towers.append({
            "lon": lon,
            "lat": lat,
            "network_class": coverage["class"],
            "radius": coverage["radius"]
        })
    return towers

# Save towers to a CSV file
def save_towers_to_csv(towers, filename="synthetic_towers.csv"):
    with open(filename, "w") as f:
        f.write("lon,lat,network_class,radius\n")
        for tower in towers:
            f.write(f"{tower['lon']},{tower['lat']},{tower['network_class']},{tower['radius']}\n")

if __name__ == "__main__":
    towers = generate_towers()
    save_towers_to_csv(towers)
    print(f"Generated {len(towers)} synthetic towers and saved to synthetic_towers.csv")