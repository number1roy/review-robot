from agent import review

if __name__ == '__main__':
    print(review({'command':'review','files':[{'path':'price.py','diff':
        '@@ -1,2 +1,2 @@\n def total(price, count):\n-    return price * count\n+    return price + count'}]}))
