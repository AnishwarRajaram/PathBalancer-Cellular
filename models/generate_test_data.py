import pandas as pd

# Paths to the input and output CSV files
input_csv_path = "processed_training_data.csv"
output_csv_path = "test_data.csv"

def generate_test_data(input_csv, output_csv, test_size=0.2):
    # Load the processed training data
    df = pd.read_csv(input_csv)

    # Sort the data if necessary (e.g., by 'id' or another column)
    df = df.sort_values(by='id')  # Replace 'id' with the appropriate column if needed

    # Extract the last 20% of the data
    split_index = int(len(df) * (1 - test_size))
    test_data = df.iloc[split_index:]

    # Save the test data to a new CSV file
    test_data.to_csv(output_csv, index=False)
    print(f"Test data saved to {output_csv}")

if __name__ == "__main__":
    generate_test_data(input_csv_path, output_csv_path)