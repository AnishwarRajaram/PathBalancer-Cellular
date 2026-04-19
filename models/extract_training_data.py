import json
import csv
from shapely.geometry import shape, Point

# Paths to the GeoJSON file and output CSV
geojson_path = "../bangalore_export_geojson_uid_8a1a2e0f-28f5-4ba1-b951-c5e0a8c0d6a9/bangalore_export.geojson"
output_csv_path = "processed_training_data.csv"

# Function to process GeoJSON file
def process_geojson(geojson_path, output_csv_path):
    with open(geojson_path, 'r') as file:
        data = json.load(file)

        # Open CSV for writing
        with open(output_csv_path, 'w', newline='') as csvfile:
            fieldnames = ['id', 'geometry', 'type', 'properties', 'length']
            writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
            writer.writeheader()

            # Iterate through features
            for feature in data['features']:
                geometry = feature.get('geometry', {})
                properties = feature.get('properties', {})

                # Filter telecom towers
                if properties.get('man_made') == 'communications_tower' or properties.get('tower:type') == 'communication':
                    writer.writerow({
                        'id': properties.get('id', 'unknown'),
                        'geometry': json.dumps(geometry),
                        'type': 'tower',
                        'properties': json.dumps(properties)
                    })

                # Filter roads
                elif properties.get('highway') is not None:
                    road_length = calculate_length(geometry)
                    writer.writerow({
                        'id': properties.get('id', 'unknown'),
                        'geometry': json.dumps(geometry),
                        'type': 'road',
                        'properties': json.dumps(properties),
                        'length': road_length
                    })

# Calculate length for road geometries
def calculate_length(geometry):
    try:
        geom = shape(geometry)
        return geom.length
    except Exception as e:
        print(f"Error calculating length: {e}")
        return 0

if __name__ == "__main__":
    process_geojson(geojson_path, output_csv_path)
    print(f"Processed data saved to {output_csv_path}")