"""The simulation: Vantage without a broker login, a market data feed or an API key.

Only the outside services are replaced. The proposal, the rules, the approval and the stop handling are the same code
that runs on the server.

  gateway.py   IBKR: accounts, order matching, fills
  market.py    prices, volumes and history, made from a seed
  yahoo.py     the functions of yfinance that the code calls, on the made-up market
  clock.py     the time of the simulated day
  guard.py     blocks the network and other programs, refuses a real account
  inbox.py     the iPhone app and Supabase, in memory
  claude.py    a scripted Claude, or the real one
  run.py       the command: connects the parts, runs the day, asks and prints
"""
