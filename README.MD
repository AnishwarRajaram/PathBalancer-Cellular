# Cellular-Aware Routing Project

A location-based routing system that optimizes paths based on cellular coverage quality using A* algorithm with configurable coverage weighting.

## Overview

This project demonstrates cellular-aware routing in Bangalore's HSR Layout area, where the routing algorithm considers both distance and cellular coverage quality when computing optimal paths. The system uses PostGIS for spatial data processing and FastAPI for the routing backend.

## Architecture

### Database (PostgreSQL + PostGIS)
- **cellular_simulation** - Main database on PostgreSQL 17
- **osm_raw** - Raw OpenStreetMap GeoJSON data (493 ways, 75 nodes)
- **roads** - Filtered highway ways with SRID 4326
- **cell_towers** - 12 synthetic towers across HSR Layout bbox
- **road_coverage** - Roads with coverage classification (good/fair/poor/none)
- **roads_split** - Roads split at intersections for better graph connectivity
- **road_vertices** - Snapped endpoints for graph construction

### Backend Services
- **pg_tileserv** (port 7800) - Serves MVT tiles for map visualization
- **FastAPI Router** (port 8000) - A* routing algorithm with coverage weighting
- **Map Frontend** (port 7800) - Interactive map with route comparison

### Coverage Classification
Coverage is assigned spatially across HSR Layout:
- **West areas**: poor/none coverage
- **East areas**: good coverage
- **Penalties**: good (0.0), fair (1.0), poor (2.5), none (6.0)

## Algorithm

The routing uses modified A* with cost function:
```
f(n) = g(n) + h(n) + W * coverage_penalty(n) * length(n)
```

Where:
- **W = 0.0**: Pure shortest path (ignores coverage)
- **W = 0.5**: Balanced routing
- **W = 1.0**: Strongly prefers good-coverage roads

## Setup

### Prerequisites
```bash
# Install dependencies
pip install fastapi uvicorn asyncpg

# Database setup (PostgreSQL 17 + PostGIS)
createdb cellular_simulation
psql cellular_simulation -c "CREATE EXTENSION postgis;"
```

### Database Schema
```sql
-- Load OSM data
-- Create coverage classifications
-- Split roads at intersections
-- Generate vertices
```

### Run Services
```bash
# Start tile server
pg_tileserv &

# Start routing API
cd cellular-app
W=0.5 uvicorn main:app --reload --port 8000

# Open map frontend
# Access via pg_tileserv on port 7800
```

## API Endpoints

### Health Check
```bash
GET /health
```
Returns graph statistics and default W value.

### Route Calculation
```bash
GET /route?ox=77.6330&oy=12.9050&dx=77.6460&dy=12.9190&w=0.0
```
Parameters:
- `ox, oy`: Origin longitude, latitude
- `dx, dy`: Destination longitude, latitude  
- `w`: Coverage weight (0.0-1.0)

### Route Comparison
```bash
GET /compare?ox=77.6330&oy=12.9050&dx=77.6460&dy=12.9190
```
Returns three routes simultaneously:
- Fastest (W=0.0)
- Balanced (W=0.5)
- Best Coverage (W=1.0)

## Graph Statistics

- **Vertices**: 668 nodes after splitting
- **Edges**: 493 base edges, expanded in roads_split
- **Degree Distribution**: 
  - Degree 6: 6 nodes
  - Degree 5: 3 nodes  
  - Degree 4: 4 nodes
  - Degree 3: 19 nodes
  - Degree 2: 198 nodes
  - Degree 1: 344 nodes (cul-de-sacs and stubs)

## Usage Examples

### Basic Routing
```bash
# Fastest path (ignores coverage)
curl "http://localhost:8000/route?ox=77.6330&oy=12.9050&dx=77.6460&dy=12.9190&w=0.0"

# Coverage-optimized path
curl "http://localhost:8000/route?ox=77.6330&oy=12.9050&dx=77.6460&dy=12.9190&w=1.0"
```

### Comparison
```bash
# Compare all three routing strategies
curl "http://localhost:8000/compare?ox=77.6330&oy=12.9050&dx=77.6460&dy=12.9190"
```

## Response Format

```json
{
  "geojson": {
    "type": "Feature",
    "geometry": {"type": "LineString", "coordinates": [...]},
    "properties": {}
  },
  "total_length_m": 1250.5,
  "edge_count": 15,
  "W": 0.5,
  "coverage_summary": {
    "good": 60.0,
    "fair": 20.0, 
    "poor": 15.0,
    "none": 5.0
  },
  "origin_node": 123,
  "dest_node": 456
}
```

## Development Status

### Completed
- [x] PostGIS database setup with OSM data
- [x] Coverage classification system
- [x] Road splitting at intersections
- [x] A* routing algorithm with coverage weighting
- [x] FastAPI backend with route endpoints
- [x] MVT tile serving via pg_tileserv
- [x] Interactive map frontend

### In Progress
- [ ] Frontend integration with coverage weight slider
- [ ] Real-time route re-computation
- [ ] Route overlay visualization

### Future Enhancements
- [ ] Real cellular tower data integration
- [ ] Dynamic coverage based on time/day
- [ ] Multi-criteria routing (traffic, elevation, etc.)
- [ ] Route export capabilities
- [ ] Performance optimization for larger areas

## Technical Notes

- Coordinate System: WGS84 (SRID 4326)
- Distance Calculation: Haversine formula
- Graph Type: Undirected adjacency list
- Heuristic: Straight-line distance (admissible)
- Coverage Penalties: Configurable via COVERAGE_PENALTY dict

## Troubleshooting

### Common Issues
1. **No path found**: Check if origin/destination are within graph bounds
2. **Connection reset**: Verify uvicorn is running on port 8000
3. **Empty graph**: Ensure roads_split table is populated

### Debug Commands
```bash
# Check graph health
curl "http://localhost:8000/health"

# Verify database connectivity
psql cellular_simulation -c "SELECT COUNT(*) FROM roads_split;"

# Check tile server
curl "http://localhost:7800/health"
```

## License

MIT License - see LICENSE file for details.