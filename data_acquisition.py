class DataAcquisition:
    # 127.0.0.1 refers to localhost on local machine and 7497 is the default port for paper trading socket connections
    def __init__(self, host='127.0.0.1', port=7497, client_id=1):
        self.host = host
        self.port = port
        self.client_id = client_id

    def get_spx_option_chains(self, target_strike):
        # TODO: Replace this mock implementation with the actual IBKR socket connection

        # Temporary mock data returned for local testing
        return [
            {'strike': target_strike, 'dte': 1, 'bid': 12.50, 'ask': 12.70, 'type': 'call'},
            {'strike': target_strike, 'dte': 30, 'bid': 45.00, 'ask': 45.50, 'type': 'call'}
        ]