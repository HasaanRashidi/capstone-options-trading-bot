import torch
from ml_engine import MLEngineTrainer

def test_ai_module_detailed():
    print("=== IEEE 1012 AI Module Diagnostic Report ===")
    
    # 1. Generate synthetic dataset
    X_train = torch.randn(100, 6)
    y_train = torch.randint(0, 2, (100, 1)).float()
    X_val = torch.randn(20, 6)
    y_val = torch.randint(0, 2, (20, 1)).float()

    trainer = MLEngineTrainer(input_dim=6, learning_rate=0.001)
    
    # 2. Detailed Training Phase
    print("\n[+] Training Phase Progress:")
    for epoch in range(1, 6):
        trainer.optimizer.zero_grad()
        preds = trainer.model(X_train)
        loss = trainer.criterion(preds, y_train)
        loss.backward()
        trainer.optimizer.step()
        print(f"  - Epoch {epoch}/5 | Loss: {loss.item():.4f}")

    # 3. Detailed Validation & Threshold Optimization
    print("\n[+] Threshold Optimization Scan:")
    trainer.model.eval()
    best_threshold = 0.5
    max_acc = 0.0
    
    with torch.no_grad():
        val_preds = trainer.model(X_val)
        for threshold in [0.4, 0.45, 0.5, 0.55, 0.6]:
            acc = ((val_preds > threshold).float() == y_val).float().mean().item()
            print(f"  - Testing Threshold {threshold:.2f} -> Validation Accuracy: {acc * 100:.1f}%")
            if acc > max_acc:
                max_acc = acc
                best_threshold = threshold

    print(f"\n[+] Optimization Result: Optimal Threshold = {best_threshold} (Accuracy: {max_acc * 100:.1f}%)")
    print("=== AI Module Verification Complete ===")

if __name__ == "__main__":
    test_ai_module_detailed()