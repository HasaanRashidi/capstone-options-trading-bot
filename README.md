# capstone-options-trading-bot
Ontario Tech University Capstone Project G34-4 — Automated options trading bot for forward testing credit spread strategies.

----------------------------------------------------

## Module Explanation

`data_acquisition.py` reads the option market data from IBKR and sends it to the AI Module (`ml_engine.py`).

`ml_engine.py` learns patterns from the option market data to predict profitable S&P 500 calendar spread setups. It considers market features such as volatility, strike prices, and days to expiration, and outputs a probability score that indicates whether a trade should be taken.  

`test_ai.py` is like an automated sandbox script that feeds mock data to the AI Module (`ml_engine.py`) to verify the mathematical pipeline. It checks if the model can initialize process feature tensors, complete training epochs via backpropagation, and execute decision threshold optimization without crashing. These components are validated with synthetic data to guarantee that the AI Module's code is structurally sound before live market data is introduced.

----------------------------------------------------

## TODOs and Limitations

The system as it is will not satisfy CAPSTONE Project requirements. Without live data, we can't say for sure whether or not these modules will truly perform as well as expected.

Currently, we still need to implement a Feature Storage Module to calculate and normalize Greeks and IV features. We also need a Safety Supervisor module for error logging and an Order Manager for atomic multi-leg order handling. Most importantly, we need that live IBKR socket connection inside `data_acquisition.py` to fully run the project, and a `main.py` to manage all the modules and conduct end-to-end system testing.