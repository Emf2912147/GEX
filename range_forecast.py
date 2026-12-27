#!/usr/bin/env python3
"""Expected high-to-low range of the next session, from the VIX.

    log(range) = level[symbol] + SLOPE * log(VIX close)

Fitted 2026-12-27 on 520 symbol-sessions (Sep 4 to Dec 23, 2026); range is
ln(high / low) of the following session. Walk-forward from the 36th session on,
it cut squared error 35% for SPX, 34% SPY, 35% QQQ, 30% IWM, 26% GLD, 19% SMH,
16% XLK and 14% XLF against each symbol's own average range. For TLT it was 9%
WORSE, so TLT gets no forecast. The 80% band held 79% of the time.

Realized volatility and the gamma regime were tried as extra inputs. Realized
volatility made it worse. The regime improved it 1 to 2% (t = 0.8), too little
to rely on, so neither is in the model. It says nothing about direction.

One selloff and one rebound are all the data there is: refit after about 60 more
sessions. In the second half of the sample SPX ranges ran above the forecast.
"""
import math

FITTED_THROUGH = "2026-12-23"
SLOPE = 1.2186
LEVEL = {"SPX": -8.2057, "SPY": -8.1990, "QQQ": -7.7965, "IWM": -7.9078,
         "XLK": -7.4384, "SMH": -7.0176, "XLF": -8.0398, "GLD": -8.1036}
BAND = (-0.5129, 0.5135)          # 10th and 90th percentile of the log error
VIX_FITTED = (13.0, 40.0)         # outside this the model is extrapolating


def forecast(symbol, spot, vix):
    """{'pts','pct','lo_pts','hi_pts'} or None when there is no usable model."""
    level = LEVEL.get(symbol)
    if level is None or not spot or not vix or not (vix > 0):
        return None
    mid = level + SLOPE * math.log(vix)
    pct = [math.expm1(math.exp(mid + e)) for e in (0.0, *BAND)]
    return {"pct": pct[0], "pts": pct[0] * spot, "lo_pts": pct[1] * spot,
            "hi_pts": pct[2] * spot,
            "extrapolated": not (VIX_FITTED[0] <= vix <= VIX_FITTED[1])}
