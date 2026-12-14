"""Supplier price-list processing (ТЗ STERBRUST_SKU_PRICE_MODULE_KAMI_V5).

Read a supplier price list, convert prices by the official CBR rate, join the
rows with the SKU parse and a read-only snapshot of the Sterbrust site by
supplier article, and build two files: a summary workbook for people and a
price file for manual KDA import.  Nothing here writes to the Sterbrust site.
"""
