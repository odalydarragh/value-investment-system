"""Generate an offline, synthetic snapshot with sixteen operating peers."""

import json


CUTOFF = "2024-06-28T16:05:00-04:00"


def snapshot():
    dataset = {
        "universe": {
            "name": "Synthetic US equities",
            "source": "fixture:universe",
            "effective_date": "2024-06-01",
            "available_at": "2024-06-01T12:00:00Z",
            "members": [],
        },
        "prices": [],
        "trailing": [],
        "annual": [],
    }
    dataset["universe"]["members"].append(
        dict(issuer_id="BANK", security_id="BANK-A", ticker="BANK", sector="Financials", kind="bank")
    )
    for index in range(16):
        issuer = f"CO{index:02}"
        dataset["universe"]["members"].append(
            dict(
                issuer_id=issuer, security_id=f"{issuer}-A", ticker=issuer,
                sector="Industrials", kind="operating",
            )
        )
        dataset["prices"].append(dict(
            security_id=f"{issuer}-A", period="2024-06-28",
            available_at="2024-06-28T16:00:00-04:00", source=f"fixture:price:{issuer}",
            currency="USD", close=10, market_cap=1000,
        ))
        dataset["trailing"].append(dict(
            issuer_id=issuer, period="2024-03-31",
            available_at="2024-05-01T12:00:00Z", source=f"fixture:trailing:{issuer}",
            currency="USD", operating_income=50 + 10 * index, operating_cash_flow=70 + 10 * index,
            capex=20, debt=100 - 5 * index, cash=10, preferred_equity=0, minority_interest=0,
            ebitda=-10 if index == 0 else 200, interest_expense=10,
        ))
        for year in range(2019, 2024):
            dataset["annual"].append(dict(
                issuer_id=issuer, period=f"{year}-12-31",
                available_at=f"{year + 1}-03-01T12:00:00Z",
                source=f"fixture:annual:{issuer}:{year}", currency="USD",
                operating_income=50 + 10 * index, operating_cash_flow=70 + 10 * index,
                capex=20, tax_rate=0.25, invested_capital_start=500, invested_capital_end=500,
            ))
    return dataset


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
