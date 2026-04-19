import torch
import torch.nn as nn
import torch.optim as optim
from torch.utils.data import DataLoader, Dataset
import pandas as pd
from tqdm import tqdm
from sklearn.model_selection import train_test_split

if torch.backends.mps.is_available() and torch.backends.mps.is_built():
    device = torch.device("mps")
    print("MPS device found")
else:
    device = torch.device("cpu")
    print("MPS device not found, using CPU")

# Define the dataset class
class RoadCoverageDataset(Dataset):
    def __init__(self, data):
        self.data = data

    def __len__(self):
        return len(self.data)

    def __getitem__(self, idx):
        return self.data[idx]['features'], self.data[idx]['label']

# Define the model
class CoverageModel(nn.Module):
    def __init__(self, input_size):
        super(CoverageModel, self).__init__()
        self.fc = nn.Sequential(
            nn.Linear(input_size, 128),
            nn.ReLU(),
            nn.Linear(128, 64),
            nn.ReLU(),
            nn.Linear(64, 1),
            nn.Sigmoid()
        )

    def forward(self, x):
        return self.fc(x)

# Training loop
def train_model(model, dataloader, criterion, optimizer, epochs=5):
    model.to(device)
    for epoch in range(epochs):
        model.train()
        running_loss = 0.0
        progress_bar = tqdm(dataloader, desc=f"Epoch {epoch+1}/{epochs}", unit="batch")
        for features, labels in progress_bar:
            features, labels = features.to(device), labels.to(device)
            optimizer.zero_grad()
            outputs = model(features).squeeze(-1)  # Squeeze the output to match target shape
            loss = criterion(outputs, labels)
            loss.backward()
            optimizer.step()
            running_loss += loss.item()
            progress_bar.set_postfix(loss=running_loss/len(dataloader))
        print(f"Epoch {epoch+1}/{epochs}, Loss: {running_loss/len(dataloader)}")

# Load data from CSV
def load_data(csv_path, test_size=0.2):
    df = pd.read_csv(csv_path)
    data = []
    for _, row in df.iterrows():
        features = [
            row['length'],  # Example feature: road length
            # Add other features here, e.g., road type encoding, etc.
        ]
        label = 1 if row['type'] == 'road' else 0  # Example label
        data.append({'features': torch.tensor(features, dtype=torch.float32), 'label': torch.tensor(label, dtype=torch.float32)})

    # Sort the data if necessary (e.g., by timestamp or index)
    data = sorted(data, key=lambda x: x['id'])  # Replace 'id' with the appropriate key if needed

    # Split the data: last 20% for testing
    split_index = int(len(data) * (1 - test_size))
    train_data = data[:split_index]
    test_data = data[split_index:]

    return train_data, test_data

if __name__ == "__main__":
    # Load the processed data
    csv_path = "processed_training_data.csv"
    train_data, test_data = load_data(csv_path)

    # Debugging: Print the number of test samples
    print(f"Number of test samples: {len(test_data)}")

    # Debugging: Print the first few test samples
    for i, sample in enumerate(test_data[:5]):
        print(f"Test sample {i}: {sample}")

    # Create datasets and dataloaders
    train_dataset = RoadCoverageDataset(train_data)
    test_dataset = RoadCoverageDataset(test_data)
    train_dataloader = DataLoader(train_dataset, batch_size=32, shuffle=True)
    test_dataloader = DataLoader(test_dataset, batch_size=32, shuffle=False)

    # Initialize the model, criterion, and optimizer
    input_size = len(train_data[0]['features'])  # Dynamically set input size
    model = CoverageModel(input_size)
    criterion = nn.BCELoss()
    optimizer = optim.Adam(model.parameters(), lr=0.001)

    # Train the model
    train_model(model, train_dataloader, criterion, optimizer)

    # Save the trained model weights and metadata
    torch.save({
        'model_state_dict': model.state_dict(),
        'input_size': input_size
    }, "trained_model.pth")
    print("Model weights and metadata saved to trained_model.pth")