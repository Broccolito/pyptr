from pyptr._typed import typed


def test_dispatch_by_class_name_and_inheritance():
    @typed
    def show(x, n=1):
        return "other"

    @show.register("builtins.dict", list)
    def _(x, n=1):
        return "container" * n

    class Mine(dict):
        pass

    assert show(3) == "other"
    assert show({}) == "container"
    assert show([], n=2) == "containercontainer"
    assert show(Mine()) == "container"
    assert show.find(int)(1) == "other"


def test_later_registration_replaces_the_cached_choice():
    @typed
    def show(x):
        return "other"

    assert show(1.5) == "other"

    @show.register(float)
    def _(x):
        return "float"

    assert show(1.5) == "float"
