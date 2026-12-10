import pytest

from expenses.splits import InvalidSplit, equal_split, validate_custom_split
from expenses.templatetags.money import rupees


def test_equal_split_exact_500_rupees_example():
    assert equal_split(50_000, 3) == [16_667, 16_667, 16_666]
    assert equal_split(10_000, 3) == [3_334, 3_333, 3_333]
    assert equal_split(250_000, 5) == [50_000, 50_000, 50_000, 50_000, 50_000]


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 7, 11, 12])
def test_equal_split_sum_balance_and_determinism_properties(n):
    sample_totals = [
        1, 2, 3, 7, 99, 100, 101, 500, 999, 1_000, 16_666, 50_000, 123_457, 9_999_999,
    ]
    for total in sample_totals:
        shares = equal_split(total, n)
        assert len(shares) == n
        assert sum(shares) == total
        assert max(shares) - min(shares) <= 1
        assert shares == sorted(shares, reverse=True)
        expected_rem = total % n
        assert all(s == shares[0] for s in shares[:expected_rem])


@pytest.mark.parametrize(
    ("total", "n"),
    [(0, 2), (-100, 2), (100, 0), (100, -1), (True, 2), (100, True), (100.0, 2)],
)
def test_equal_split_rejects_invalid_inputs(total, n):
    with pytest.raises(InvalidSplit):
        equal_split(total, n)


def test_validate_custom_split_accepts_list_or_mapping():
    validate_custom_split(50_000, 10_000, [20_000, 20_000])
    validate_custom_split(50_000, 0, {2: 30_000, 3: 20_000})


@pytest.mark.parametrize(
    ("total", "payer_share", "shares"),
    [
        (50_000, 10_000, [20_000, 19_999]),
        (50_000, -1, [25_000, 25_001]),
        (50_000, 0, [50_000, 0]),
        (50_000, 50_000, []),
        (0, 0, [0]),
        (50_000, True, [25_000, 24_999]),
        (50_000, 0, [25_000.0, 25_000]),
    ],
)
def test_validate_custom_split_rejects_bad_inputs(total, payer_share, shares):
    with pytest.raises(InvalidSplit):
        validate_custom_split(total, payer_share, shares)


def test_rupees_filter_formats_integer_paise_cleanly():
    assert rupees(50_000) == "₹500"
    assert rupees(16_667) == "₹166.67"
    assert rupees(250_000) == "₹2,500"
    assert rupees(10_000_000) == "₹1,00,000"
    assert rupees(5) == "₹0.05"
    assert rupees(0) == "₹0"
    assert rupees(None) == ""
