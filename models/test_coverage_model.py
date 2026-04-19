import torch
from torch.utils.data import DataLoader, Dataset
# Ensure train_coverage_model.py exists in your directory
from train_coverage_model import CoverageModel 

# Initialize device
if torch.backends.mps.is_available() and torch.backends.mps.is_built():
    device = torch.device("mps")
    print("MPS device found")
else:
    device = torch.device("cpu")
    print("MPS device not found, using CPU")

# Define the testing function
def test_model(model, dataloader):
    model.to(device)
    model.eval()
    predictions = []
    with torch.no_grad():
        for features, _ in dataloader:
            features = features.to(device)
            outputs = model(features)
            predictions.extend(outputs.cpu().numpy())
    return predictions

class TestDataset(Dataset):
    def __init__(self, data):
        self.data = data
    def __len__(self):
        return len(self.data)
    def __getitem__(self, idx):
        # Ensure 'features' is a key in your data dictionary/object
        return self.data[idx]['features'], 0 

if __name__ == "__main__":
    
    # Load the test data from the generated CSV file
    import pandas as pd

    test_csv_path = "test_data.csv"
    test_df = pd.read_csv(test_csv_path)

    # Debugging: Print the column names and first few rows of the test data
    print("Test data columns:", test_df.columns)
    print("First few rows of test data:")
    print(test_df.head())

    # Update the data loading logic to use the 'length' column as features
    test_data = []
    for _, row in test_df.iterrows():
        test_data.append({
            'features': torch.tensor([row['length']]),  # Use 'length' as the feature
            'label': torch.tensor(0)  # Placeholder label, adjust if actual labels are available
        })

    # Create the test dataset and dataloader
    test_dataset = TestDataset(test_data)
    test_dataloader = DataLoader(test_dataset, batch_size=32, shuffle=False)

    # Load the model weights and metadata
    try:
        # Reference: https://pytorch.org
        checkpoint = torch.load("trained_model.pth", map_location=device)
        input_size = checkpoint['input_size']
        print(input_size)
        model = CoverageModel(input_size)
        model.load_state_dict(checkpoint['model_state_dict'])
        
        print(f"Number of test samples: {len(test_dataloader.dataset)}")

        # Run testing
        all_predictions = test_model(model, test_dataloader)
        print(f"Generated {len(all_predictions)} predictions.")
        
    except FileNotFoundError:
        print("Error: 'trained_model.pth' not found.")

    # Evaluate predictions
    from sklearn.metrics import mean_squared_error

    # Placeholder ground truth labels (adjust if actual labels are available)
    ground_truth = [0] * len(all_predictions)  # Replace with actual labels if available

    # Calculate Mean Squared Error (MSE)
    mse = mean_squared_error(ground_truth, all_predictions)
    print(f"Mean Squared Error (MSE): {mse}")

    # Additional evaluation metrics can be added here
