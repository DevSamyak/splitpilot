from django import template

from expenses.splits import format_rupees

register = template.Library()
register.filter("rupees", format_rupees)
rupees = format_rupees
