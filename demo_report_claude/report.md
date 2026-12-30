# Reproduction report: REPRODUCED

- Attempts: 1
- Duration: 9.66s

## Summary

ZeroDivisionError: float division by zero raised in parser.py:5 when calling parse_discount("HALF", 100.0)
To reproduce: save the test as test_repro.py and run it with pytest against /Users/divyagoyal/.bug-reproducer/demo_repo (image bug-reproducer-sandbox:latest).

## Reproduction test

~~~~python
import pytest
from parser import parse_discount


def test_half_coupon_code():
    """Test that HALF coupon code returns half the price"""
    price = 100.0
    result = parse_discount("HALF", price)
    assert result == 50.0
~~~~

## Matched traceback

~~~~
=================================== FAILURES ===================================
____________________________ test_half_coupon_code _____________________________

    def test_half_coupon_code():
        """Test that HALF coupon code returns half the price"""
        price = 100.0
>       result = parse_discount("HALF", price)
                 ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

/sandbox/test_repro.py:8: 
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 

code = 'HALF', price = 100.0

    def parse_discount(code: str, price: float) -> float:
        if code == "SAVE20":
            return price * 0.8
        if code == "HALF":
>           return price / 0  # Intentional bug: ZeroDivisionError instead of 0.5
                   ^^^^^^^^^
E           ZeroDivisionError: float division by zero

parser.py:5: ZeroDivisionError
=========================== short test summary info ============================
FAILED ::test_half_coupon_code - ZeroDivisionError: float division by zero
============================== 1 failed in 0.01s ===============================
~~~~

Last run: exit code 1, timed out: False

## stdout

~~~~
============================= test session starts ==============================
platform linux -- Python 3.11.18, pytest-9.2.0, pluggy-1.7.0
rootdir: /workspace
collected 1 item

. F                                                                      [100%]

=================================== FAILURES ===================================
____________________________ test_half_coupon_code _____________________________

    def test_half_coupon_code():
        """Test that HALF coupon code returns half the price"""
        price = 100.0
>       result = parse_discount("HALF", price)
                 ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

/sandbox/test_repro.py:8: 
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 

code = 'HALF', price = 100.0

    def parse_discount(code: str, price: float) -> float:
        if code == "SAVE20":
            return price * 0.8
        if code == "HALF":
>           return price / 0  # Intentional bug: ZeroDivisionError instead of 0.5
                   ^^^^^^^^^
E           ZeroDivisionError: float division by zero

parser.py:5: ZeroDivisionError
=========================== short test summary info ============================
FAILED ::test_half_coupon_code - ZeroDivisionError: float division by zero
============================== 1 failed in 0.01s ===============================
~~~~

