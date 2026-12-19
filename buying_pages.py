"""Editorial allowlist. Preview each route before explicitly enabling indexing."""
PAGES = {
    "camera-phones-under-50000": ("Camera phones under Rs 50,000", "camera", 50000, "any",
        "Compare listed camera hardware, then check sample photos for colour and low-light detail."),
    "gaming-phones-under-60000": ("Gaming phones under Rs 60,000", "performance", 60000, "any",
        "Check the chipset, physical RAM and refresh rate. Sustained game performance depends on cooling."),
    "samsung-phones-under-50000": ("Samsung phones under Rs 50,000", "value", 50000, "Samsung",
        "Compare Galaxy models within your limit and check the storage option on each retailer page."),
    "mobiles-under-30000": ("Mobile phones under Rs 30,000", "value", 30000, "any",
        "Compare entry-level smartphones and allow room in your budget for any accessories you need."),
    "battery-phones-under-40000": ("Battery phones under Rs 40,000", "battery", 40000, "any",
        "Compare battery capacity and charging specifications. Actual endurance varies with screen and network use."),
    "pta-approved-iphones-under-150000": ("PTA-approved iPhones under Rs 150,000", "value", 150000, "Apple",
        "These listings require a retailer approval claim. Check the device IMEI and warranty before payment."),
}
