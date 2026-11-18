import torch # Import PyTorch deep learning framework
import torch.nn as nn # import neural network modules
import torch.optim as optim # import optimization algorithms

class CalendarSpreadClassifier(nn.Module):
    def __init__(self, input_dim=6):
        super().__init__() # initialize parent nn.Module
        self.network = nn.Sequential(
            nn.Linear(input_dim, 32), # first linear layer mapping inputs to 32 nodes
            nn.ReLU(), # ReLU activation function for non-linearity
            nn.Linear(32, 16), # Second linear layer reducing to 16 nodes
            nn.ReLU(), # ReLU activation function
            nn.Linear(16, 1), # Final linear layer reducing to 1 output logit
            nn.Sigmoid() # sigmoid activation outputting a probability between 0 and 1
        )

    def forward(self, x):
        return self.network(x) # Pass feature tensor through network layers

class MLEngineTrainer:
    def __init__(self, input_dim=6, learning_rate=0.001):
        self.model = CalendarSpreadClassifier(input_dim) # Instantiate neural network model
        self.criterion = nn.BCELoss() # Binary Cross Entropy loss function for probability targets
        self.optimizer = optim.Adam(self.model.parameters(), lr=learning_rate) # Adam optimizer for weight updates

    def train_model(self, X_train, y_train, epochs=10):
        for epoch in range(epochs):
            self.optimizer.zero_grad() # clears gradients from previous step
            predictions = self.model(X_train) # Forward pass to generate predictions
            loss = self.criterion(predictions, y_train) # Compute binary cross entropy loss
            loss.backward() # Back Propogate loss to compute gradients
            self.optimizer.step() # Update model weights using optimizer

    def optimize_parameters(self, val_features, val_labels):
        self.model.eval() # set model to evaluation mode
        best_threshold = 0.5 # Initialize baseline decision threshold
        with torch.no_grad():
            preds = self.model(val_features) # run validation predictions
            # Simple grid search loop to find optimal decision threshold maximizing accuracy
            for threshold in [0.4, 0.45, 0.5, 0.55, 0.6]:
                acc = ((preds > threshold).float() == val_labels).float().mean()
                if acc > 0.8: # Example optimization condition
                    best_threshold = threshold
        return best_threshold # return optimized model parameter threshold

