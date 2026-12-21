"""组合根：唯一知道「这是一个产品」的地方。

bootstrap 装配全部功能域并定义产品的生命周期：application 持有
ServiceContainer 与运行时接线，persistent 桥接存储与执行引擎，各
*_wiring 模块把域服务接进统一运行时。bootstrap 认识所有域，但没有任何
域认识 bootstrap——入口点（interfaces）通过 main() 模式调用它。
"""
